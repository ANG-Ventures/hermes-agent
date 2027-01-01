"""t_54bbaca0: a kanban wake child runs on the PARENT's model by default (Ace msg
1573512367600308385); the operator can override it per card (``wake-model:``), per session and
globally, and an overridden wake names its model on the surfaced line."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from types import SimpleNamespace

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway import kanban_wake_child_route as wcr
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401  (env is a fixture)
    _REAL_RUN_ENTRY, _card, _claimed_entry, _verdict, _worker_close, env,
)

SLOTS = {"opus": "claude-opus-5-5", "fable": "claude-fable-5-2"}
_REAL_READ = wcr.read_provider_routing
CATALOG = {"claude-alr": ("claude-opus-5-5", "claude-fable-5-2"),
           "claude-elr": ("claude-opus-5-5", "claude-fable-5-2"),
           "claude-dtlr": ("claude-opus-5-5", "claude-fable-5-2")}


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    from hermes_cli import model_registry

    monkeypatch.setattr(model_registry, "slot_view", lambda: dict(SLOTS))
    monkeypatch.setattr(model_registry, "catalog_for", lambda p, **_k: CATALOG.get(p, ()))
    monkeypatch.setattr(wcr, "_delegation_cfg", lambda: {})
    monkeypatch.setattr(wcr, "read_provider_routing", lambda: None)   # no provider_routing block


def _parent(provider="claude-elr", model="claude-fable-5-2", **extra):
    return SimpleNamespace(provider=provider, model=model, session_id="sid-parent", **extra)


def _cfg(**wc):
    return {"boomerang": {"wake_child": wc}}


def _capture_delegate(monkeypatch):
    from agent.subagents import spawn as delegate_tool

    calls = []

    def fake(**kw):
        calls.append(kw)
        return json.dumps({"results": [{"status": "completed", "summary": "ok"}]})

    monkeypatch.setattr(delegate_tool, "delegate_task", fake)
    return calls


# --- the default: unchanged ----------------------------------------------------------------


def test_default_unchanged_no_override_runs_the_parent_route(monkeypatch):
    """No card line, no session or global key: the delegate call is byte-for-byte the old one
    (the parent's route, a fork, no model or provider pin)."""
    assert wcr.requested(None, "home-1") == (None, None)
    assert ah._wake_route({"task_id": "t_1", "home_sid": "home-1"}, _parent()) is None
    calls = _capture_delegate(monkeypatch)
    assert ah._run_child_delegate(_parent(), "goal", "fork") == ("completed", "ok")
    [kw] = calls
    assert set(kw) == {"goal", "inherit_context", "inherit_mode", "parent_agent", "studio_reason"}
    assert kw["inherit_mode"] == "fork" and kw["inherit_context"] is True


def test_fresh_wake_child_runs_the_parent_route_with_the_brief_and_no_history(monkeypatch):
    """t_cbd87e59: no live parent (or an override the fork cannot carry): the child is FRESH on the
    parent's route (lane, model, chain) with the written brief; never inherit_context, never a fold."""
    calls = _capture_delegate(monkeypatch)
    assert ah._run_child_delegate(_parent(), "goal", ah.MODE_FRESH) == ("completed", "ok")
    [kw] = calls
    assert set(kw) == {"goal", "context", "parent_route_only", "parent_agent", "studio_reason"}
    assert kw["parent_route_only"] is True and kw["context"] == ah.FRESH_BRIEF


def test_inherit_at_any_level_is_the_parent():
    assert wcr.resolve_route("inherit", "claude-alr") is None
    assert wcr.resolve_route("parent", "claude-alr") is None


# --- the card line -------------------------------------------------------------------------


@pytest.mark.parametrize("body, want", [
    ("operator-read: required\nwake-model: opus\n", "opus"),
    ("  Wake-Model:   claude-alr/claude-opus-5-5  ", "claude-alr/claude-opus-5-5"),
    ("wake-model: fable\nwake-model: opus", "opus"),      # the last line wins
    ("the wake-model: opus is inline prose", None),       # a whole line only
    ("wake-model:", None),
    (None, None),
])
def test_card_line(body, want):
    assert wcr.card_wake_model(body) == want


# --- precedence ------------------------------------------------------------------------------


def test_precedence_card_session_global():
    cfg = _cfg(model="fable", sessions={"home-1": "claude-dtlr/claude-opus-5-5"})
    assert wcr.requested("opus", "home-1", cfg) == ("opus", "card")
    assert wcr.requested(None, "home-1", cfg) == ("claude-dtlr/claude-opus-5-5", "session")
    assert wcr.requested(None, "home-2", cfg) == ("fable", "global")
    assert wcr.requested(None, "home-2", {}) == (None, None)


# --- resolution ------------------------------------------------------------------------------


def test_slot_keeps_the_parent_lane():
    route = wcr.resolve_route("opus", "claude-elr", source="card")
    assert (route["model"], route["provider"], route["source"]) == ("claude-opus-5-5", "claude-elr", "card")


def test_global_provider_names_the_lane():
    route = wcr.resolve_route("opus", "claude-elr", delegation_cfg=_cfg(provider="claude-alr"))
    assert route["provider"] == "claude-alr"


# --- t_e9167996: a slot carries the lane ``model.aliases`` names for it --------------------------


def _write_aliases(**aliases):
    """A real config.yaml in the test home: the alias table is read by the real loader."""
    import yaml
    from hermes_constants import get_hermes_home

    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump({"model": {"aliases": aliases}}))


def _lists(monkeypatch, **lanes):
    from hermes_cli import model_registry

    table = {k.replace("_", "-"): v for k, v in lanes.items()}
    monkeypatch.setattr(model_registry, "catalog_for", lambda p, **_k: table.get(p, ()))


_OPUS_LIST = ("claude-opus-5-5",)
_DUET_LIST = ("duet", "opus-t", "fable-t", "sonnet-t")


@pytest.mark.parametrize("source", ["card", "session", "global"])
def test_slot_the_parent_lane_does_not_list_runs_on_its_alias_lane(monkeypatch, source):
    """The 12-31 wakes: a claude-duet home, ``wake_child.model: opus``, ``opus: claude-alr/opus``."""
    _write_aliases(opus="claude-alr/opus")
    _lists(monkeypatch, claude_duet=_DUET_LIST, claude_alr=_OPUS_LIST)
    route = wcr.resolve_route("opus", "claude-duet", source=source)
    assert (route["model"], route["provider"]) == ("claude-opus-5-5", "claude-alr")


def test_slot_on_its_alias_lane_runs_while_the_list_cannot_be_read(monkeypatch):
    """The other 12-31 form: ``unverifiable: claude-opus-5-6 on claude-alr``, a lane serving Opus."""
    _write_aliases(opus="claude-alr/opus")
    _lists(monkeypatch)
    for parent_lane in ("claude-alr", "claude-duet"):
        assert wcr.resolve_route("opus", parent_lane, source="global")["provider"] == "claude-alr"
    # wake_child.provider is a lane the config names too, and the alias never replaces it
    cfg = _cfg(provider="claude-dtlr")
    assert wcr.resolve_route("opus", "claude-duet", delegation_cfg=cfg)["provider"] == "claude-dtlr"


def test_alias_lane_never_overrides_a_listing_parent_or_wake_child_provider(monkeypatch):
    _write_aliases(opus="claude-alr/opus")
    assert wcr.resolve_route("opus", "claude-elr", source="card")["provider"] == "claude-elr"
    _lists(monkeypatch, claude_duet=_DUET_LIST, claude_alr=_OPUS_LIST)
    with pytest.raises(wcr.Unusable, match="unknown: claude-opus-5-5 on claude-duet"):
        wcr.resolve_route("opus", "claude-alr", delegation_cfg=_cfg(provider="claude-duet"))


@pytest.mark.parametrize("aliases, reason", [
    ({}, "unverifiable"),                                                          # no lane named
    ({"opus": {"model": "opus", "base_url": "http://127.0.0.1:9/v1"}}, "unverifiable"),   # an endpoint
    ({"opus": "claude-dtlr/opus"}, "unverifiable"),                                # a lane that refuses it
])
def test_slot_with_no_usable_configured_lane_stays_unusable(monkeypatch, aliases, reason):
    _write_aliases(**aliases)
    _lists(monkeypatch, claude_dtlr=("claude-fable-5-2",))
    with pytest.raises(wcr.Unusable, match=f"{reason}: claude-opus-5-5 on local-lane"):
        wcr.resolve_route("opus", "local-lane", source="global")


def test_alias_lane_only_applies_to_a_slot_and_keeps_the_filter_rule(monkeypatch):
    _write_aliases(opus="claude-alr/opus")
    _lists(monkeypatch, claude_duet=_DUET_LIST, claude_alr=_OPUS_LIST)
    with pytest.raises(wcr.Unusable, match="unknown"):   # a bare id names no slot
        wcr.resolve_route("claude-opus-5-5", "claude-duet", source="global")
    with pytest.raises(wcr.Unusable, match="routing filters"):
        wcr.resolve_route("opus", "claude-duet", source="global", live_routing={"data_collection": "deny"})


# --- t_a88e2722: a seat reserved for Fable lists Opus and refuses it ------------------------------

_SEAT = "claude-alx-27"


@pytest.fixture
def reserved_seat(monkeypatch, claude_lane_table):
    """The 12-31 relay table: seat 27 in ``fable_enforced_keys``. Yields the relay reads made."""
    from hermes_cli import kanban_provider_health as ph

    reads = []

    def fetch(url, _cache, _provider):
        reads.append(url)
        return {"fable_enforced_keys": ["sub-vps-27"]}

    monkeypatch.setattr(ph, "_fetch", fetch)
    monkeypatch.setattr(ph, "_SEAT_TABLES", {})
    monkeypatch.setattr(ph, "configured_pool_health_urls", lambda: dict(ph.DEFAULT_POOL_HEALTH_URLS))
    both = ("claude-opus-5-5", "claude-fable-5-2")
    _lists(monkeypatch, claude_alx_27=both, claude_alx_26=both, claude_alr=both)
    return reads


def test_slot_leaves_a_seat_reserved_for_fable_for_its_alias_lane(reserved_seat):
    _write_aliases(opus="claude-alr/opus")
    for _wake in range(3):
        assert wcr.resolve_route("opus", _SEAT, source="global")["provider"] == "claude-alr"
    assert reserved_seat == []   # another model's pin: the relay is not even asked about the seat
    assert wcr.resolve_route("fable", _SEAT, source="global", parent=_parent(_SEAT))["provider"] == _SEAT   # serves Fable


@pytest.mark.parametrize("value", ["opus", "claude-opus-5-5"])
def test_with_no_alias_a_wake_leaves_a_reserved_seat_for_its_family_pool(reserved_seat, value):
    """t_afe3da49, owner ruling 2026-12-19: as if the seat was in the pool."""
    assert wcr.resolve_route(value, _SEAT, source="global", parent=_parent(_SEAT))["provider"] == "claude-alr"


@pytest.mark.parametrize("value, parent_lane, wc, alias", [
    ("opus", "claude-duet", {}, {"opus": f"{_SEAT}/opus"}),           # the alias names the reserved seat
    ("opus", "claude-alr", {"provider": _SEAT}, {"opus": "claude-alr/opus"}),   # so does wake_child.provider
    (f"{_SEAT}/claude-opus-5-5", "claude-alr", {}, {}),
])
def test_no_override_form_starts_on_a_reserved_seat(reserved_seat, value, parent_lane, wc, alias):
    _write_aliases(**alias)
    with pytest.raises(wcr.Unusable):
        wcr.resolve_route(value, parent_lane, source="global", delegation_cfg=_cfg(**wc))


def test_reserved_seat_is_named_as_the_reason(reserved_seat):
    with pytest.raises(wcr.Unusable, match=f"fable_reserved: claude-opus-5-5 on {_SEAT}"):
        wcr.resolve_route(f"{_SEAT}/opus", "claude-alr", source="global")


def test_reserved_alias_lane_is_the_one_named_in_the_reason(reserved_seat):
    """Prism a9562ba7e7a9: the home's lane never listed Opus; the lane that was held is the alias's."""
    _write_aliases(opus=f"{_SEAT}/opus")
    with pytest.raises(wcr.Unusable, match=f"^fable_reserved: claude-opus-5-5 on {_SEAT}$"):
        wcr.resolve_route("opus", "claude-duet", source="global")


@pytest.mark.parametrize("meta", ["on", ["claude-fable"], 1, True, {"fable_class_families": "claude-fable"}])
def test_malformed_relay_metadata_never_breaks_a_wake(monkeypatch, reserved_seat, meta):
    """Prism 2caad942316e: an unreadable ``fable_reserve`` block means the default Fable families."""
    from hermes_cli import kanban_provider_health as ph

    monkeypatch.setattr(ph, "_fetch", lambda *_a: {"fable_enforced_keys": ["sub-vps-27"], "fable_reserve": meta})
    assert ph.seat_fable_reserved(_SEAT, "claude-opus-5-5")
    assert not ph.seat_fable_reserved(_SEAT, "claude-fable-5-2")


def test_unread_relay_table_and_a_lifted_reservation_keep_the_seat(monkeypatch, reserved_seat):
    from hermes_cli import kanban_provider_health as ph

    now = [1000.0]
    monkeypatch.setattr(ph.time, "monotonic", lambda: now[0])
    assert ph.seat_fable_reserved(_SEAT, "claude-opus-5-5")
    monkeypatch.setattr(ph, "_fetch", lambda *_a: {"fable_enforced_keys": []})
    now[0] += ph._SEAT_TABLE_TTL_S
    assert wcr.resolve_route(f"{_SEAT}/opus", "claude-alr", source="global")["provider"] == _SEAT
    monkeypatch.setattr(ph, "_fetch", lambda *_a: None)
    now[0] += ph._SEAT_TABLE_TTL_S
    assert wcr.resolve_route(f"{_SEAT}/opus", "claude-alr", source="global")["provider"] == _SEAT


def _write_model_config(**model):
    import yaml
    from hermes_constants import get_hermes_home

    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump({"model": model}))


@pytest.mark.parametrize("alias", ["opus", {"model": "opus"}])
@pytest.mark.parametrize("default_list", [_OPUS_LIST, ()])
def test_alias_with_no_provider_names_no_lane(monkeypatch, alias, default_list):
    """Prism f75a7bc17581: the loader fills a providerless alias in with ``model.provider``. The operator
    named no lane for the slot, so the wake is not sent to the profile's default one."""
    _write_model_config(provider="claude-alr", aliases={"opus": alias})
    _lists(monkeypatch, claude_duet=_DUET_LIST, claude_alr=default_list)
    with pytest.raises(wcr.Unusable, match="unknown: claude-opus-5-5 on claude-duet"):
        wcr.resolve_route("opus", "claude-duet", source="global")
    # the same words with the lane written out do name it
    _write_model_config(provider="cpa", aliases={"opus": "claude-alr/opus"})
    assert wcr.resolve_route("opus", "claude-duet", source="global")["provider"] == "claude-alr"


@pytest.mark.parametrize("alias, lane", [("opus", None), ({"model": "opus"}, None), ("auto/opus", None),
                                         ("claude-alr/opus", "claude-alr")])
def test_cold_wake_does_not_inherit_the_default_provider_either(monkeypatch, alias, lane):
    """The cold swap reads the same alias row (``_configured_slot_runtime``)."""
    _write_model_config(provider="cpa", aliases={"opus": alias})
    _lists(monkeypatch, claude_duet=_DUET_LIST)
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", lambda p, **_k: {"provider": p})
    if lane:
        assert wcr.cold_route("fable", {"provider": "claude-duet"}, None)[1] == {"provider": lane}
    else:
        with pytest.raises(wcr.NoColdLane, match="names no lane for opus"):
            wcr.cold_route("fable", {"provider": "claude-duet"}, None)


@pytest.mark.parametrize("auto", ["auto", " Auto "])
def test_wake_child_provider_auto_is_not_a_named_lane(monkeypatch, auto):
    """Prism cfdbf7db2a60: only a lane the operator named is used while its model list cannot be read."""
    _write_aliases(opus="claude-alr/opus")
    _lists(monkeypatch)
    with pytest.raises(wcr.Unusable, match="unverifiable: claude-opus-5-5 on auto"):
        wcr.resolve_route("opus", "claude-duet", source="global", delegation_cfg=_cfg(provider=auto))


def test_provider_slash_model():
    route = wcr.resolve_route("claude-dtlr/claude-opus-5-5", "claude-elr")
    assert (route["model"], route["provider"]) == ("claude-opus-5-5", "claude-dtlr")


@pytest.mark.parametrize("value", ["opsu", "claude-alr/claude-nope-1", "nolane/claude-opus-5-5"])
def test_unknown_value_is_unusable(value):
    with pytest.raises(wcr.Unusable):
        wcr.resolve_route(value, "claude-alr", source="global", task_id="t_x")


# --- the card line takes a slot name only (Prism cdec138fffac) -------------------------------


@pytest.mark.parametrize("value", ["claude-dtlr/claude-opus-5-5", "claude-opus-5-5", "claude-alr/opus"])
def test_card_line_refuses_anything_but_a_slot(value):
    with pytest.raises(wcr.Unusable, match="slot name only"):
        wcr.resolve_route(value, "claude-elr", source="card")
    # the operator's config keys still take provider/model and bare ids
    assert wcr.resolve_route(value, "claude-elr", source="session")["model"] == "claude-opus-5-5"


# --- unreadable config values are reported, not skipped -------------------------------------------


@pytest.mark.parametrize("cfg", [_cfg(model=123), _cfg(sessions="opus"), _cfg(sessions={"home-1": ["opus"]})])
def test_unreadable_config_value_is_unusable(cfg):
    with pytest.raises(wcr.Unusable, match="unreadable"):
        value, source = wcr.requested(None, "home-1", cfg)
        wcr.resolve_route(value, "claude-elr", source=source)
    assert wcr.requested("opus", "home-1", cfg) == ("opus", "card")   # a card line still wins


# --- Prism bd8cd36ed8a8: a slot's target id is never split into provider/model ---------------------


def test_slot_target_with_a_namespace_stays_one_model_id(monkeypatch):
    from hermes_cli import model_registry

    monkeypatch.setattr(model_registry, "slot_view", lambda: {"opus": "anthropic/claude-opus-4.6"})
    monkeypatch.setattr(model_registry, "catalog_for",
                        lambda p, **_k: ("anthropic/claude-opus-4.6",) if p == "openrouter" else ())
    route = wcr.resolve_route("opus", "openrouter", source="card")
    assert (route["model"], route["provider"]) == ("anthropic/claude-opus-4.6", "openrouter")


# --- Prism 8b65f0d36f77: the session override is keyed by the RESOLVED home session id -------------


def test_session_override_found_by_the_resolved_home_session_id(monkeypatch):
    monkeypatch.setattr(wcr, "_delegation_cfg", lambda: _cfg(sessions={"sid-parent": "opus"}))
    route = ah._wake_route({"task_id": "t_1", "home_sid": "agent:main:discord:group:123"}, _parent(), {})
    assert (route["source"], route["model"]) == ("session", "claude-opus-5-5")


# --- Prism 3d5c62bd0009: a same-lane override never drops the parent's privacy/routing filters ------


def test_parent_filter_attribute_makes_any_model_override_unusable():
    parent = SimpleNamespace(**vars(_parent()), provider_data_collection="deny")
    for value, source in (("opus", "card"), ("claude-alr/opus", "global")):   # same lane or another
        with pytest.raises(wcr.Unusable, match=r"^provider routing filters are configured$"):
            wcr.resolve_route(value, "claude-elr", source=source, parent=parent)
    assert wcr.resolve_route("opus", "claude-elr", source="card", parent=_parent())["provider"] == "claude-elr"


def test_override_runs_fresh_pinned(monkeypatch):
    """t_cbd87e59 (ruling 10:22 item 6): a model override never folds the parent, busy or idle; the
    child is fresh on its own model with the brief."""
    calls = _capture_delegate(monkeypatch)
    route = wcr.resolve_route("opus", "claude-elr")
    tok = wcr.CURRENT_ROUTE.set(route)
    try:
        ah._run_child_delegate(_parent(), "goal", ah.MODE_FRESH)
    finally:
        wcr.CURRENT_ROUTE.reset(tok)
    [kw] = calls
    assert "inherit_mode" not in kw and "inherit_context" not in kw and "parent_route_only" not in kw
    assert (kw["model"], kw["provider"], kw["context"]) == ("claude-opus-5-5", "claude-elr", ah.FRESH_BRIEF)
    assert kw["credentials_cfg"]["fallback_providers"] == []   # no chain of its own: failure -> the parent


# --- an override that fails: the parent's model and chain run the wake (Ace msg 1573514581643370666) ---
# The default's chain (item 4a) is tests/integration/test_boomerang_parent_routing_http.py::
# test_real_boomerang_fails_over_to_wire_sentinel: the real run_child walks the PARENT's chain.


def test_failed_override_reruns_on_the_parent_route(monkeypatch, caplog):
    from agent.subagents import spawn as delegate_tool

    calls = []

    def fake(**kw):
        calls.append(kw)
        if kw.get("provider"):
            return json.dumps({"error": "provider claude-elr: 529 overloaded"})
        return json.dumps({"results": [{"status": "completed", "summary": "ok"}]})

    monkeypatch.setattr(delegate_tool, "delegate_task", fake)
    route = {**wcr.resolve_route("opus", "claude-elr"), "parent_mode": "fork"}
    tok = wcr.CURRENT_ROUTE.set(route)
    try:
        with caplog.at_level(logging.WARNING):
            assert ah._run_child_delegate(_parent(), "goal", ah.MODE_FRESH) == ("completed", "ok")
    finally:
        wcr.CURRENT_ROUTE.reset(tok)
    first, second = calls
    assert first["provider"] == "claude-elr"
    assert set(second) == {"goal", "inherit_context", "inherit_mode", "parent_agent", "studio_reason"}   # the parent's route + chain
    assert second["inherit_mode"] == "fork"
    assert route["fell_back"] == ("wake-model opus failed (provider claude-elr: 529 overloaded), "
                                  "ran on parent claude-elr/claude-fable-5-2")


_RAISE = object()


@pytest.mark.parametrize("override_result, why", [
    ({"status": "timeout", "summary": "child timed out after 600s"}, "timeout: child timed out after 600s"),
    ({"status": "error", "error": "401 unauthorized"}, "error: 401 unauthorized"),
    ({"status": "interrupted", "interrupt_message": "watchdog"}, "interrupted: watchdog"),
    ({"status": "completed", "summary": ""}, "completed: empty final message"),
    ({"status": "failed", "error": "lane exhausted"}, "lane exhausted"),
    (_RAISE, "error: RuntimeError: delegate_task blew up"),
])
def test_any_non_success_override_reruns_on_the_parent(monkeypatch, override_result, why):
    """Ace msg 1573514581643370666: whatever goes wrong on the override, the wake runs on the parent. Except a
    safety refusal (1588115356671545405): test_a_safety_refusal_ends_the_chain."""
    from agent.subagents import spawn as delegate_tool

    calls = []

    def fake(**kw):
        calls.append(kw)
        if kw.get("provider"):
            if override_result is _RAISE:
                raise RuntimeError("delegate_task blew up")
            return json.dumps({"results": [override_result]})
        return json.dumps({"results": [{"status": "completed", "summary": "ok"}]})

    monkeypatch.setattr(delegate_tool, "delegate_task", fake)
    route = {**wcr.resolve_route("opus", "claude-elr"), "parent_mode": "fork"}
    tok = wcr.CURRENT_ROUTE.set(route)
    try:
        assert ah._run_child_delegate(_parent(), "goal", ah.MODE_FRESH) == ("completed", "ok")
    finally:
        wcr.CURRENT_ROUTE.reset(tok)
    first, second = calls
    assert first["provider"] == "claude-elr" and "provider" not in second and second["inherit_mode"] == "fork"
    assert route["fell_back"] == f"wake-model opus failed ({why}), ran on parent claude-elr/claude-fable-5-2"


def test_a_stop_on_an_overridden_child_is_not_rerun(monkeypatch):
    from gateway.run import _INTERRUPT_REASON_STOP
    from agent.subagents import spawn as delegate_tool

    calls = []

    def fake(**kw):
        calls.append(kw)
        return json.dumps({"results": [{"status": "interrupted", "interrupt_message": _INTERRUPT_REASON_STOP}]})

    monkeypatch.setattr(delegate_tool, "delegate_task", fake)
    route = wcr.resolve_route("opus", "claude-elr")
    tok = wcr.CURRENT_ROUTE.set(route)
    try:
        assert ah._run_child_delegate(_parent(), "goal", ah.MODE_FRESH)[0] == "stopped"
    finally:
        wcr.CURRENT_ROUTE.reset(tok)
    assert len(calls) == 1 and "fell_back" not in route


# --- through dispatch -> run_entry --------------------------------------------------------------


def _run_capturing(env, entry, provider="claude-elr", reasoning=None):
    seen = []

    async def resolved():
        return _parent(provider, reasoning_config=reasoning), "fork"

    claim = {}

    def child(parent, goal, mode):
        seen.append((mode, wcr.CURRENT_ROUTE.get()))
        claim.update(ah.BoomerangWakeState().get_claim(entry["key"]))   # the running claim
        return "failed", "boom"

    env["monkeypatch"].setattr(ah, "parent_resolver", lambda *_a, **_k: resolved())
    env["monkeypatch"].setattr(ah, "run_child", child)
    env["runner"]._provider_routing = {}
    asyncio.run(_REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState()))
    return seen, claim


def test_busy_live_parent_with_model_override_runs_fresh_never_a_fold(env):
    """Ruling 2026-12-09 10:22 item 6 (F81 #5): a configured model override on a BUSY live parent's
    wake never sends that parent's history as a summary; the child is fresh on its own model."""
    tid = _card(env, body="do the thing\nwake-model: opus\n")
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    calls = _capture_delegate(env["monkeypatch"])
    busy_view = _parent("claude-elr")
    busy_view._fork_turn_in_flight = True   # a view cut from a mid-turn parent (_busy_fork_parent)

    async def resolved():
        return busy_view, "fork"

    env["monkeypatch"].setattr(ah, "parent_resolver", lambda *_a, **_k: resolved())
    env["runner"]._provider_routing = {}
    asyncio.run(_REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState()))
    assert calls, "no child was dispatched"
    kw = calls[0]
    assert kw["parent_agent"] is busy_view and kw["model"] == "claude-opus-5-5"
    assert not ({"inherit_context", "inherit_mode", "parent_route_only"} & set(kw)), kw
    assert kw["context"] == ah.FRESH_BRIEF


def _busy_uncuttable(provider, history, **extra):
    """A mid-turn agent ``_busy_fork_parent`` finds no cut in, with the attributes AIAgent declares."""
    return _parent(provider, base_url="http://chat", api_key="synthetic", client=None, _client_kwargs={},
                   _fallback_chain=[], _session_messages=history, _fork_compaction_pending=False,
                   _cached_system_prompt="prompt", **extra)


_MID_TURN = [{"role": "user", "content": "q"},
             {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "t"}}]}]


def _no_turn_yet():
    return _busy_uncuttable("claude-elr", list(_MID_TURN))


def _duet_after_a_compaction():
    """claude-duet names no seat, so its answers stamp no ``last_served_at``: after a compaction nothing ever says
    the new rows are cached (``served_since_compaction``), although the chat has finished turns."""
    from agent.fork_ext.relay_headers import note_main_turn_served_by

    agent = _busy_uncuttable("claude-duet", [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}],
                             _fork_compacted_at=1.0)
    note_main_turn_served_by(agent, "claude-duet", {"x-duet-seat": "sub-vps-14"})
    return agent


def _run_on_busy_chat(rig, agent, **wake_child):
    """The real resolver, dispatcher and child runner on a chat whose turn never ends. Each poll of the parent wait
    moves the clock 100 s. Returns ``(polls, delegate calls, claim)``."""
    import time

    tid = _card(rig, body="do the thing")
    _worker_close(tid)
    entry = _claimed_entry(rig, tid)
    mp, runner, polls, real_sleep = rig["monkeypatch"], rig["runner"], [], asyncio.sleep

    async def sleep(seconds, *a):
        if seconds == 1.0:
            polls.append(seconds)
        await real_sleep(0)

    mp.setattr(ah, "_time", SimpleNamespace(**{**vars(time), "monotonic": lambda: 100.0 * len(polls)}))
    mp.setattr(asyncio, "sleep", sleep)
    mp.setattr(wcr, "_delegation_cfg", lambda: _cfg(**wake_child))
    runner._running_agents, runner._provider_routing = {rig["group"].session_key: agent}, {}
    calls, running = _capture_delegate(mp), {}

    def child(*args):
        running.update(ah.BoomerangWakeState().get_claim(entry["key"]))   # the closed claim keeps fewer fields
        return ah._run_child_delegate(*args)

    mp.setattr(ah, "run_child", child)
    asyncio.run(_REAL_RUN_ENTRY(runner, entry, ah.BoomerangWakeState()))
    return polls, calls, {**running, **ah.BoomerangWakeState().get_claim(entry["key"])}


@pytest.mark.parametrize("busy", [_no_turn_yet, _duet_after_a_compaction])
def test_helper_on_its_own_model_does_not_wait_for_a_chat_it_cannot_fork(env, busy):  # health: allow F811 -- pytest fixture
    """t_cb78318b: it waited 300 s for a fork parent it never uses, then failed (276 events in 24 h)."""
    from tools.delegate_tool_fork import _parent_history, fork_cut

    agent = busy()
    history = list(agent._session_messages)
    assert ah._busy_fork_parent(agent) is None
    polls, calls, claim = _run_on_busy_chat(env, agent, model="claude-alr/opus")
    assert polls == []
    [kw] = calls
    assert (kw["provider"], kw["model"], kw["context"]) == ("claude-alr", "claude-opus-5-5", ah.FRESH_BRIEF)
    assert not ({"inherit_context", "inherit_mode", "parent_route_only"} & set(kw)), kw
    assert claim["inherit_mode"] == ah.MODE_FRESH and claim["wake_model_override"] == "claude-alr/claude-opus-5-5"
    assert "not forkable" not in str(claim.get("reason"))
    # What the fresh child reads of its parent is the chat's; the history is left out, so no later fork can use it.
    parent = kw["parent_agent"]
    assert (parent.session_id, parent.provider) == (agent.session_id, agent.provider)
    assert fork_cut(parent, _parent_history(parent)) == (None, False)
    assert agent._session_messages == history


@pytest.mark.parametrize("wake_child", [{}, {"model": "no-such-model"}])
def test_helper_on_the_chats_model_still_waits_for_a_fork_and_fails(env, wake_child):  # health: allow F811 -- pytest fixture
    polls, calls, claim = _run_on_busy_chat(env, _no_turn_yet(), **wake_child)
    assert len(polls) == 3 and calls == []   # 300 s at 100 s a poll
    assert "live parent not forkable after 300 s" in claim["reason"] and claim["outcome"] == "failed"


def test_default_unchanged_through_dispatch(env):
    tid = _card(env, body="no override here")
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    assert entry["wake_model"] is None
    seen, claim = _run_capturing(env, entry)
    assert seen == [("fork", None)]
    assert claim["inherit_mode"] == "fork" and not claim.get("wake_model_override")


def test_card_line_overrides_through_dispatch(env):
    tid = _card(env, body="do the thing\nwake-model: opus\n")
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    assert entry["wake_model"] == "opus"
    seen, claim = _run_capturing(env, entry)
    [(mode, route)] = seen
    assert mode == ah.MODE_FRESH and (route["model"], route["provider"]) == ("claude-opus-5-5", "claude-elr")
    assert claim["inherit_mode"] == ah.MODE_FRESH and claim["wake_model_override"] == "claude-elr/claude-opus-5-5"


def test_unknown_card_value_still_runs_the_wake_on_the_parent(env):
    tid = _card(env, body="wake-model: opsu")
    _worker_close(tid)
    seen, claim = _run_capturing(env, _claimed_entry(env, tid))
    assert seen == [("fork", None)] and not claim.get("wake_model_override")
    assert claim["wake_model_fallback"].startswith("wake-model opsu not usable (")


@pytest.mark.parametrize("body, why", [
    ("wake-model: opsu", "the card line takes a model-routing slot name only"),
    ("wake-model: claude-dtlr/claude-opus-5-5", "the card line takes a model-routing slot name only"),
])
def test_unusable_override_is_surfaced_on_the_wake_line(env, body, why):
    """Item 2: an override that cannot be used is SURFACED to the home, not only logged."""
    tid = _card(env, body=body)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    calls = []

    async def resolved():
        return _parent(), "fork"

    def fake(**kw):
        calls.append(kw)
        return json.dumps({"results": [{"status": "completed", "summary": "no verdict"}]})

    from agent.subagents import spawn as delegate_tool

    mp = env["monkeypatch"]
    env["runner"]._provider_routing = {}
    mp.setattr(ah, "parent_resolver", lambda *_a, **_k: resolved())
    mp.setattr(ah, "run_child", ah._run_child_delegate)
    mp.setattr(delegate_tool, "delegate_task", fake)
    asyncio.run(_REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState()))
    assert len(calls) == 1 and "provider" not in calls[0] and calls[0]["inherit_mode"] == "fork"
    label = body.split(": ", 1)[1]
    want = f"wake-model {label} not usable ({why}), ran on parent claude-elr/claude-fable-5-2"
    turns = [t.text for t in env["adapter"].handled]
    assert turns and all(want in t.split("\n")[0] for t in turns), turns


def test_failed_override_surfaces_the_fallback_line_through_run_entry(env):
    tid = _card(env, body="wake-model: opus")
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    calls = []

    async def resolved():
        return _parent(), "fork"

    def fake(**kw):
        calls.append(kw)
        if kw.get("provider"):
            return json.dumps({"error": "lane down"})
        return json.dumps({"results": [{"status": "completed", "summary": "no verdict"}]})

    from agent.subagents import spawn as delegate_tool

    mp = env["monkeypatch"]
    env["runner"]._provider_routing = {}
    mp.setattr(ah, "parent_resolver", lambda *_a, **_k: resolved())
    mp.setattr(ah, "run_child", ah._run_child_delegate)
    mp.setattr(delegate_tool, "delegate_task", fake)
    asyncio.run(_REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState()))
    assert len(calls) == 2 and calls[1]["inherit_mode"] == "fork"
    turns = [t.text for t in env["adapter"].handled]
    want = "wake-model opus failed (lane down), ran on parent claude-elr/claude-fable-5-2"
    assert turns and all(want in t.split("\n")[0] for t in turns), turns


def test_surfaced_line_names_an_overridden_model():
    base = {"task_id": "t_1", "row": "completed", "inherit_mode": "fresh", "claimed_at": 0, "wake_text": "w"}
    plain = ah.finding_text(base, {"summary": "s"}, "child surfaced").split("\n")[0]
    assert "model" not in plain
    over = ah.finding_text({**base, "wake_model_override": "claude-alr/claude-opus-5-5"},
                           {"summary": "s"}, "child surfaced").split("\n")[0]
    assert "(completed, fresh, model claude-alr/claude-opus-5-5," in over
    note = "wake-model opus failed (lane down), ran on parent claude-elr/claude-fable-5-2"
    fell = ah.finding_text({**base, "wake_model_override": "claude-alr/claude-opus-5-5", "wake_model_fallback": note,
                            "wake_model_fallback_ran": True}, {"summary": "s"}, "child completed").split("\n")[0]
    assert f"(completed, fresh, {note}," in fell
    eff = ah.finding_text({**base, "wake_effort_applied": "medium"}, {"summary": "s"}, "child surfaced").split("\n")[0]
    assert "(completed, fresh, effort medium," in eff


# --- item 5: the effort override (Ace msgs 1573526187576401950, 1573526653924151358) ---------------


@pytest.mark.parametrize("body, want", [
    ("wake-effort: medium", "medium"), ("  Wake-Effort:  xhigh ", "xhigh"), ("the wake-effort: low inline", None),
])
def test_card_effort_line(body, want):
    assert wcr.card_wake_effort(body) == want


def test_effort_accepts_every_runtime_level_and_nothing_else():
    from hermes_constants import VALID_REASONING_EFFORTS

    for word in ("none", *VALID_REASONING_EFFORTS):
        assert wcr.resolve_effort(word.upper(), source="card") == word
    assert wcr.resolve_effort("inherit", source="card") is None
    for bad in ("hgih", "claude-alr/claude-opus-5-5", "medium; rm -rf"):
        with pytest.raises(wcr.Unusable, match="effort must be one of none"):
            wcr.resolve_effort(bad, source="card")


def test_effort_precedence_card_session_global():
    cfg = _cfg(effort="low", effort_sessions={"home-1": "high"})
    assert wcr.requested_effort("medium", "home-1", cfg) == ("medium", "card")
    assert wcr.requested_effort(None, ["sid-x", "home-1"], cfg) == ("high", "session")
    assert wcr.requested_effort(None, "home-2", cfg) == ("low", "global")
    assert wcr.requested_effort(None, "home-2", _cfg(model="opus")) == (None, None)


def test_default_effort_unchanged_no_reasoning_kwarg(monkeypatch):
    calls = _capture_delegate(monkeypatch)
    ah._run_child_delegate(_parent(), "goal", "fork")
    assert "reasoning_effort" not in calls[0]


def test_effort_alone_keeps_the_parent_route_and_fork(monkeypatch):
    """Effort without wake-model: parent model, lane and mode (a fork stays a fork), new effort."""
    monkeypatch.setattr(wcr, "_delegation_cfg", lambda: _cfg(effort="medium"))
    route = ah._wake_route({"task_id": "t_1", "home_sid": "home-1"}, _parent())
    assert route == {"effort": "medium", "label": "effort medium"}
    calls = _capture_delegate(monkeypatch)
    tok = wcr.CURRENT_ROUTE.set(route)
    try:
        assert ah._run_child_delegate(_parent(), "goal", "fork") == ("completed", "ok")
    finally:
        wcr.CURRENT_ROUTE.reset(tok)
    [kw] = calls
    assert kw == {"goal": "goal", "inherit_context": True, "parent_agent": kw["parent_agent"], "studio_reason": kw["studio_reason"],
                  "inherit_mode": "fork", "reasoning_effort": "medium"}


def test_effort_with_model_rides_the_fresh_pin(monkeypatch):
    route = {**wcr.resolve_route("opus", "claude-elr"), "effort": "high"}
    kw = wcr.delegate_kwargs(route, "fork")
    assert "inherit_mode" not in kw and "inherit_context" not in kw
    assert (kw["model"], kw["reasoning_effort"]) == ("claude-opus-5-5", "high")


def test_unusable_effort_is_surfaced_and_the_model_override_still_applies(monkeypatch):
    monkeypatch.setattr(wcr, "_delegation_cfg", lambda: _cfg(effort="hgih"))
    route = ah._wake_route({"task_id": "t_1", "home_sid": "home-1", "wake_model": "opus"}, _parent(), {})
    assert route["model"] == "claude-opus-5-5" and "effort" not in route
    assert route["unusable"].startswith("wake-effort hgih not usable (effort must be one of none|")
    assert route["unusable"].endswith("), ran at the parent's effort")


def test_card_effort_through_dispatch_names_the_effort(env):
    """Review item 4: a changed effort cannot fork (the request fingerprint differs), so the wake runs
    a fresh child (t_cbd87e59) and REPORTS it; the parent's own effort keeps the fork."""
    tid = _card(env, body="wake-effort: medium")
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    assert entry["wake_effort"] == "medium"
    seen, claim = _run_capturing(env, entry)
    [(mode, route)] = seen
    assert mode == ah.MODE_FRESH and route["effort"] == "medium" and not route.get("model")
    assert route["parent_mode"] == "fork"   # a fallback still runs the parent's fork
    assert claim["wake_effort"] == "medium" and claim["inherit_mode"] == ah.MODE_FRESH
    line = ah.finding_text(claim, {"summary": "s"}, "child surfaced").split("\n")[0]
    assert f", {ah.MODE_FRESH}, effort medium," in line


def test_card_effort_equal_to_the_parent_keeps_the_fork(env):
    tid = _card(env, body="wake-effort: high")
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    seen, claim = _run_capturing(env, entry, reasoning={"enabled": True, "effort": "high"})
    [(mode, route)] = seen
    assert mode == "fork" and claim["inherit_mode"] == "fork"


# --- the delegate_task kwarg reaches the child build, fork path included ---------------------------


@pytest.mark.parametrize("mode", ["fork", None])
def test_reasoning_override_replaces_the_child_effort_on_every_path(monkeypatch, mode):
    from agent.subagents import spawn as dt
    from tools import delegate_tool_fork as fork

    seen = {}

    class Stop(Exception):
        pass

    def fake_agent(**kw):
        seen.update(kw)
        raise Stop

    monkeypatch.setattr("run_agent.AIAgent", fake_agent)
    monkeypatch.setattr(fork, "fork_eligible", lambda *a, **k: (True, ""))
    parent = SimpleNamespace(provider="claude-elr", model="claude-fable-5-2", base_url="http://x", api_key="k",
                             api_mode="anthropic_messages", reasoning_config={"enabled": True, "effort": "high"},
                             session_id="sid-parent", _delegate_depth=0, _fallback_chain=[], request_overrides={},
                             _client_kwargs={}, _session_messages=[], enabled_toolsets=["file"])
    with pytest.raises(Exception):
        dt._build_child_agent(task_index=0, goal="g", context=None, toolsets=None, model=None, max_iterations=3,
                              task_count=1, parent_agent=parent, inherit_context=True, inherit_mode=mode,
                              reasoning_override={"enabled": True, "effort": "medium"})
    assert seen, "the child build never reached AIAgent"
    assert seen["reasoning_config"] == {"enabled": True, "effort": "medium"}


def test_changed_effort_fork_is_refused_by_the_fingerprint_check(monkeypatch):
    """Review item 4: past the constructor. The fork child carries the new effort, the request
    fingerprint differs on reasoning_config only, and the fork is refused as an effort override
    (t_cbd87e59 r3: never a fold, never a fresh rebuild; the wake itself runs a changed effort fresh
    before it asks, test_card_effort_through_dispatch_names_the_effort)."""
    from agent.subagents import spawn as dt
    from tools import delegate_tool_fork as fork

    parent = SimpleNamespace(provider="claude-elr", model="claude-fable-5-2", base_url="http://x", api_key="k",
                             api_mode="anthropic_messages", reasoning_config={"enabled": True, "effort": "high"},
                             session_id="sid-parent", _delegate_depth=0, _fallback_chain=[], request_overrides={},
                             _client_kwargs={}, _session_messages=[], enabled_toolsets=["file"],
                             _cached_system_prompt="SYS", _cached_system_prompt_static="SYS", tools=[],
                             _cache_ttl=None, _use_prompt_caching=True, _use_native_cache_layout=True,
                             max_tokens=None, ephemeral_system_prompt=None, prefill_messages=None)
    built, ineligible = [], []

    class Stop(Exception):
        pass

    def fake_agent(**kw):
        built.append(kw)
        if len(built) > 1:
            raise Stop
        child = SimpleNamespace(**{**vars(parent), "reasoning_config": kw["reasoning_config"],
                                   "session_id": "sid-child"})
        child.close = lambda *a, **k: None
        return child

    monkeypatch.setattr("run_agent.AIAgent", fake_agent)
    monkeypatch.setattr(fork, "fork_eligible", lambda *a, **k: (True, ""))
    monkeypatch.setattr(fork, "log_ineligible", lambda reason, *a, **k: ineligible.append(reason))
    with pytest.raises(fork.ForkRefused) as exc:
        dt._build_child_agent(task_index=0, goal="g", context=None, toolsets=None, model=None, max_iterations=3,
                              task_count=1, parent_agent=parent, inherit_context=True, inherit_mode="fork",
                              reasoning_override={"enabled": True, "effort": "medium"})
    assert ineligible == ["explicit_child_route"] and exc.value.reason == "explicit_child_route"
    assert len(built) == 1 and built[0]["reasoning_config"] == {"enabled": True, "effort": "medium"}


def test_delegate_task_refuses_an_unknown_effort():
    from agent.subagents import spawn as dt

    out = json.loads(dt.delegate_task(goal="g", reasoning_effort="hgih", parent_agent=_parent()))
    assert "not a known effort" in out["error"]


# --- second-vendor read of 502098b3 (card comment 442351) ------------------------------------------


def _run_entry_with(env, body, fake, *, parent=None, routing=None, draining=False):
    """A real _run_entry_scoped with ``fake`` as delegate_task; returns (entry, home turns)."""
    from agent.subagents import spawn as delegate_tool

    tid = _card(env, body=body)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    p = parent or _parent()

    async def resolved():
        return p, "fork"

    mp = env["monkeypatch"]
    env["runner"]._provider_routing = {} if routing is None else routing
    if draining:
        env["runner"]._draining = True
    mp.setattr(ah, "parent_resolver", lambda *_a, **_k: resolved())
    mp.setattr(ah, "run_child", ah._run_child_delegate)
    mp.setattr(delegate_tool, "delegate_task", fake)
    asyncio.run(_REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState()))
    return entry, [t.text for t in env["adapter"].handled]


def _parent_only(calls):
    def fake(**kw):
        calls.append(kw)
        return json.dumps({"results": [{"status": "completed", "summary": "no verdict"}]})
    return fake


# card comment 443064 item 1: a MODEL override is not usable whenever ANY provider routing filter
# is configured anywhere, or the routing config cannot be read. No lane comparison, no aliases.

_FILTERED = "provider routing filters are configured"


def _surfaced(turns, want):
    assert turns and all(want in t.split("\n")[0] for t in turns), turns


@pytest.mark.parametrize("routing", [
    {"only": ["Anthropic"]},                                   # flat filter
    {"data_collection": "deny"},
    {"models": {"claude-opus-5-5": {"only": ["Anthropic"]}}},  # per-model filter only
])
def test_any_configured_filter_makes_the_model_override_unusable(env, routing):
    env["monkeypatch"].setattr(wcr, "read_provider_routing", lambda: routing)
    calls = []
    _, turns = _run_entry_with(env, "wake-model: opus", _parent_only(calls))
    assert len(calls) == 1 and "provider" not in calls[0] and calls[0]["inherit_mode"] == "fork"
    _surfaced(turns, f"wake-model opus not usable ({_FILTERED}), ran on parent claude-elr/claude-fable-5-2")


def test_filter_in_the_gateway_memory_copy_is_enough(env):
    calls = []
    _, turns = _run_entry_with(env, "wake-model: opus", _parent_only(calls), routing={"sort": "price"})
    assert len(calls) == 1 and "provider" not in calls[0]
    _surfaced(turns, f"wake-model opus not usable ({_FILTERED})")


# t_5f9a53d4: the parent's fork is refused (22 claims on 2026-12-31, claude-duet): no helper ran, and every line says so


def _refuses_the_fork(calls):
    from tools.delegate_tool_fork import refuse_live_parent_fork

    def fake(**kw):
        calls.append(kw)
        if kw.get("inherit_mode") != "fork":
            return json.dumps({"error": "lane down"})
        try:
            refuse_live_parent_fork(kw["parent_agent"], "same_lane")
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
    return fake


@pytest.mark.parametrize("body, tried, note", [
    ("wake-model: opsu", ["fork"],
     "wake-model opsu not usable (the card line takes a model-routing slot name only); "
     "no helper ran, the home chat took the wake"),
    ("wake-effort: hgih", ["fork"], "; no helper ran, the home chat took the wake"),
    ("wake-model: opsu\nwake-effort: hgih", ["fork"], "; no helper ran, the home chat took the wake"),
    ("wake-model: opus", [None, "fork"],   # the override's helper did run, and failed
     "wake-model opus failed (lane down); no helper ran on parent claude-elr/claude-fable-5-2, "
     "the home chat took the wake"),
])
def test_refused_fork_line_says_no_helper_ran(env, caplog, body, tried, note):
    calls = []
    with caplog.at_level(logging.WARNING, logger=ah.logger.name):
        entry, turns = _run_entry_with(env, body, _refuses_the_fork(calls))
    assert [c.get("inherit_mode") for c in calls] == tried
    logged = [r.getMessage() for r in caplog.records if r.name == ah.logger.name]
    _surfaced(turns, note)
    assert any(entry["task_id"] in line and line.endswith(note) for line in logged), logged
    for line in (turns[0], *logged):
        assert "ran on parent" not in line.replace("no helper ran on parent", "") and "ran at the" not in line, line
        assert line.count("no helper ran") <= 1, line


def test_refused_rerun_does_not_hide_the_interrupted_helper(env):
    """Prism ee7004fc3c16: the parent's helper ran and was interrupted; only its one rerun was refused."""
    calls = []
    refuse = _refuses_the_fork([])

    def fake(**kw):
        calls.append(kw)
        if len(calls) == 1:
            return json.dumps({"results": [{"status": "interrupted", "interrupt_message": "watchdog"}]})
        return refuse(**kw)

    _, turns = _run_entry_with(env, "wake-model: opsu", fake)
    assert len(calls) == 2
    _surfaced(turns, "ran on parent claude-elr/claude-fable-5-2; that helper was interrupted and not run again, "
                     "the home chat took the wake")
    assert "no helper ran" not in turns[0]


def test_unreadable_routing_config_makes_the_model_override_unusable(env):
    def broken():
        raise OSError("permission denied")

    env["monkeypatch"].setattr(wcr, "read_provider_routing", broken)
    calls = []
    _, turns = _run_entry_with(env, "wake-model: opus", _parent_only(calls))
    assert len(calls) == 1 and "provider" not in calls[0]
    _surfaced(turns, "wake-model opus not usable (provider routing could not be read), ran on parent")


def test_alias_spelling_is_refused_by_the_rule_alone(monkeypatch):
    from hermes_cli import model_registry

    monkeypatch.setattr(model_registry, "catalog_for", lambda p, **_k: ("claude-opus-5-5",) if p == "or" else ())
    monkeypatch.setattr(wcr, "read_provider_routing", lambda: {"data_collection": "deny"})
    with pytest.raises(wcr.Unusable, match=f"^{_FILTERED}$"):
        wcr.resolve_route("or/claude-opus-5-5", "openrouter", source="global", parent=_parent("openrouter"))
    monkeypatch.setattr(wcr, "read_provider_routing", lambda: None)
    assert wcr.resolve_route("or/claude-opus-5-5", "openrouter", source="global")["provider"] == "or"


@pytest.mark.parametrize("routing", [None, {}, {"only": [], "models": {}}])
def test_no_routing_filter_accepts_the_override(monkeypatch, routing):
    monkeypatch.setattr(wcr, "read_provider_routing", lambda: routing)
    assert wcr.resolve_route("opus", "claude-elr", source="card", parent=_parent())["model"] == "claude-opus-5-5"


def test_effort_override_ignores_routing_filters(monkeypatch):
    monkeypatch.setattr(wcr, "read_provider_routing", lambda: {"only": ["Anthropic"]})
    route = ah._wake_route({"task_id": "t_1", "home_sid": "h", "wake_effort": "low"}, _parent(), {"only": ["x"]})
    assert route == {"effort": "low", "label": "effort low"}


def test_read_provider_routing_tells_an_error_from_an_absent_block(monkeypatch, tmp_path):
    from gateway import run as gw_run

    monkeypatch.setattr(wcr, "read_provider_routing", _REAL_READ)
    monkeypatch.setattr(gw_run, "_gateway_config_home", lambda: tmp_path)
    assert _REAL_READ() is None                                     # no config.yaml at all
    (tmp_path / "config.yaml").write_text("model: x\n")
    assert _REAL_READ() is None                                     # no provider_routing block
    assert wcr.resolve_route("opus", "claude-elr", source="card")["model"] == "claude-opus-5-5"
    (tmp_path / "config.yaml").write_text("provider_routing:\n  models: {m: {only: [a]}}\n")
    assert _REAL_READ() == {"models": {"m": {"only": ["a"]}}}
    (tmp_path / "config.yaml").write_text("provider_routing: [unclosed\n")
    with pytest.raises(Exception):
        _REAL_READ()
    with pytest.raises(wcr.Unusable, match="^provider routing could not be read$"):
        wcr.resolve_route("opus", "claude-elr", source="card")


# item 2: a shutdown or a cancelled claim never starts a parent-route child


def test_restart_interrupt_of_an_override_is_not_rerun(env):
    from gateway.run import _INTERRUPT_REASON_GATEWAY_RESTART

    calls = []

    def fake(**kw):
        calls.append(kw)
        return json.dumps({"results": [{"status": "interrupted",
                                        "interrupt_message": _INTERRUPT_REASON_GATEWAY_RESTART}]})

    entry, turns = _run_entry_with(env, "wake-model: opus", fake, draining=True)
    assert len(calls) == 1 and calls[0]["provider"] == "claude-elr"
    claim = ah.BoomerangWakeState().get_claim(entry["key"])
    assert claim["interrupted_by_shutdown"] is True and claim["state"] not in (ah.STATE_TERMINAL,)
    assert not claim.get("wake_model_fallback") and turns == []


def test_restart_message_alone_is_not_rerun(monkeypatch):
    from gateway.run import _INTERRUPT_REASON_GATEWAY_RESTART
    from agent.subagents import spawn as delegate_tool

    calls = []

    def fake(**kw):
        calls.append(kw)
        return json.dumps({"results": [{"status": "interrupted",
                                        "interrupt_message": _INTERRUPT_REASON_GATEWAY_RESTART}]})

    monkeypatch.setattr(delegate_tool, "delegate_task", fake)
    route = wcr.resolve_route("opus", "claude-elr")
    tok = wcr.CURRENT_ROUTE.set(route)
    try:
        assert ah._run_child_delegate(_parent(), "goal", ah.MODE_FRESH) == ("interrupted", _INTERRUPT_REASON_GATEWAY_RESTART)
    finally:
        wcr.CURRENT_ROUTE.reset(tok)
    assert len(calls) == 1 and "fell_back" not in route


def test_budget_cancelled_claim_is_not_rerun(env):
    """The tick cancels a claim past its budget and interrupts the child: no parent rerun."""
    calls = []

    def fake(**kw):
        calls.append(kw)
        [key] = [k for k, c in ah.BoomerangWakeState()._claims_of(ah.BoomerangWakeState()._read()).items()
                 if c.get("state") == ah.STATE_RUNNING]
        ah.BoomerangWakeState().update_claim(key, state=ah.STATE_CANCELLED)
        return json.dumps({"results": [{"status": "interrupted", "interrupt_message": "cancelled"}]})

    entry, turns = _run_entry_with(env, "wake-model: opus", fake)
    assert len(calls) == 1 and calls[0]["provider"] == "claude-elr"
    claim = ah.BoomerangWakeState().get_claim(entry["key"])
    assert claim["state"] == ah.STATE_CANCELLED and not claim.get("wake_model_fallback")


# item 3: the fallback note is on the claim BEFORE the parent dispatch, so a raise there keeps it


def test_fallback_note_survives_a_failed_parent_dispatch(env):
    calls = []

    def fake(**kw):
        calls.append(kw)
        if kw.get("provider"):
            return json.dumps({"error": "lane down"})
        raise RuntimeError("parent lane exploded")

    entry, turns = _run_entry_with(env, "wake-model: opus", fake)
    assert len(calls) == 2 and "provider" not in calls[1]
    claim = ah.BoomerangWakeState().get_claim(entry["key"])
    assert claim["reason"] == "child failed: dispatch failed: parent lane exploded"
    note = "wake-model opus failed (lane down), ran on parent claude-elr/claude-fable-5-2"
    want = f"{note}; child failed: dispatch failed: parent lane exploded"
    assert turns and all(want in t.split("\n")[0] for t in turns), turns


# item 5: a wake_child section that is not a mapping is surfaced, not ignored


@pytest.mark.parametrize("section", [["opus"], "opus", 7])
def test_malformed_wake_child_section_is_unusable(monkeypatch, section):
    monkeypatch.setattr(wcr, "_delegation_cfg", lambda: {"boomerang": {"wake_child": section}})
    route = ah._wake_route({"task_id": "t_1", "home_sid": "home-1"}, _parent(), {})
    kind = type(section).__name__
    assert route == {"unusable": (
        f"wake-model config not usable (unreadable wake_child section {kind}), ran on parent "
        f"claude-elr/claude-fable-5-2; wake-effort config not usable (unreadable wake_child section {kind}), "
        "ran at the parent's effort")}


def test_absent_wake_child_section_is_the_default():
    for cfg in ({}, {"boomerang": {}}, {"boomerang": {"wake_child": None}}):
        assert wcr.requested(None, "home-1", cfg) == (None, None)


# card comment 443064 item 2: the STATE_RUNNING write and the gate's note write are compare-and-set
# against a cancel; a claim cancelled in between starts no child.


def test_cancel_between_route_lookup_and_running_write_starts_no_child(env):
    real = ah._wake_route

    def cancelling(entry, parent, routing=None):
        ah.BoomerangWakeState().update_claim(entry["key"], state=ah.STATE_CANCELLED)
        return real(entry, parent, routing)

    env["monkeypatch"].setattr(ah, "_wake_route", cancelling)
    calls = []
    entry, turns = _run_entry_with(env, "wake-model: opus", _parent_only(calls))
    assert calls == [] and turns == []
    assert ah.BoomerangWakeState().get_claim(entry["key"])["state"] == ah.STATE_CANCELLED


def test_cancel_after_the_gate_read_starts_no_parent_child(env):
    """The cancel lands after a read of RUNNING: the note write itself must refuse (no rerun)."""
    tid = _card(env, body="wake-model: opus")
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    state = ah.BoomerangWakeState()
    state.update_claim(entry["key"], state=ah.STATE_RUNNING)
    stale = state.get_claim(entry["key"])
    state.update_claim(entry["key"], state=ah.STATE_CANCELLED)
    real_get = ah.BoomerangWakeState.get_claim
    env["monkeypatch"].setattr(ah.BoomerangWakeState, "get_claim", lambda self, k: dict(stale))
    gate = ah._FallBackGate(env["runner"], state, entry["key"], None, "fork")
    assert gate("wake-model opus failed (x), ran on parent p/m") is False
    env["monkeypatch"].setattr(ah.BoomerangWakeState, "get_claim", real_get)
    claim = ah.BoomerangWakeState().get_claim(entry["key"])
    assert claim["state"] == ah.STATE_CANCELLED and not claim.get("wake_model_fallback")


# item 3: a failed note write does not block the parent rerun, and the home still hears the reason


def test_failed_note_write_still_reruns_on_the_parent(env):
    real = ah.BoomerangWakeState.update_claim

    def flaky(self, key, **kw):
        if "wake_model_fallback" in kw and kw.get("wake_model_fallback_ran"):
            raise OSError("disk full")
        return real(self, key, **kw)

    env["monkeypatch"].setattr(ah.BoomerangWakeState, "update_claim", flaky)
    calls = []

    def fake(**kw):
        calls.append(kw)
        if kw.get("provider"):
            return json.dumps({"error": "lane down"})
        return json.dumps({"results": [{"status": "failed", "error": "parent also down"}]})

    entry, turns = _run_entry_with(env, "wake-model: opus", fake)
    assert len(calls) == 2 and "provider" not in calls[1]
    _surfaced(turns, "wake-model opus failed (lane down), ran on parent claude-elr/claude-fable-5-2")


# item 4: card text echoed to the home line is a safe charset; exception text is cut


@pytest.mark.parametrize("body, shown", [
    ("wake-model: <@everyone>", "<invalid value>"),
    ("wake-model: " + "a" * 65, "<invalid value>"),
    ("wake-model: opsu", "opsu"),
])
def test_card_value_echo_is_restricted(env, body, shown):
    calls = []
    _, turns = _run_entry_with(env, body, _parent_only(calls))
    _surfaced(turns, f"wake-model {shown} not usable (")
    assert "@everyone" not in turns[0]
    effort = ah._wake_route({"task_id": "t_1", "home_sid": "h", "wake_effort": "<@here>"}, _parent())
    assert effort["unusable"].startswith("wake-effort <invalid value> not usable (")


def test_exception_text_on_the_wake_line_is_cut(monkeypatch):
    from hermes_cli import model_registry

    def boom(*_a, **_k):
        raise RuntimeError("x" * 500)

    monkeypatch.setattr(model_registry, "resolve", boom)
    route = ah._wake_route({"task_id": "t_1", "home_sid": "h", "wake_model": "opus"}, _parent())
    why = route["unusable"].split(" not usable (", 1)[1].rsplit("), ran on parent", 1)[0]
    assert len(why) <= 160 and why.startswith("not resolvable: xxx")


# --- t_d3b04ec1: the home line shows only what was APPLIED, and every card-derived value is wrapped ----


def _run_with_verdict(env, body, action, *, fail_override=False):
    """A real _run_entry_scoped whose parent child returns a ``action`` verdict; returns (tid, turns)."""
    from tests.gateway.test_kanban_boomerang_wake_dispatch import _verdict
    from agent.subagents import spawn as delegate_tool

    tid = _card(env, body=body)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    calls = []

    def fake(**kw):
        calls.append(kw)
        if fail_override and kw.get("provider"):
            return json.dumps({"error": "lane down"})
        return json.dumps({"results": [{"status": "completed", "summary": _verdict(entry, action)}]})

    async def resolved():
        return _parent(), "fork"

    mp = env["monkeypatch"]
    env["runner"]._provider_routing = {}
    mp.setattr(ah, "parent_resolver", lambda *_a, **_k: resolved())
    mp.setattr(ah, "run_child", ah._run_child_delegate)
    mp.setattr(delegate_tool, "delegate_task", fake)
    asyncio.run(_REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState()))
    return tid, calls, [t.text for t in env["adapter"].handled]


def test_rejected_card_effort_is_not_shown_as_applied(env):
    """A refused ``wake-effort:`` card value never reaches the header as the effort it ran at."""
    tid, calls, turns = _run_with_verdict(env, "wake-effort: <@here>", "surface")
    assert len(calls) == 1 and "reasoning_effort" not in calls[0]
    _surfaced(turns, f"child surfaced {tid}")
    head = turns[0].split("\n")[0]
    assert "wake-effort <invalid value> not usable (" in head, head
    assert ", effort " not in head and "<@here>" not in head, head


def test_applied_effort_key_is_the_header_source():
    base = {"task_id": "t_1", "row": "completed", "inherit_mode": "fresh", "claimed_at": 0, "wake_text": "w"}
    raw = ah.finding_text({**base, "wake_effort": "medium"}, {"summary": "s"}, "child surfaced").split("\n")[0]
    assert "effort" not in raw   # the card's raw value is not what ran
    ran = ah.finding_text({**base, "wake_effort": "x", "wake_effort_applied": "medium"},
                          {"summary": "s"}, "child surfaced").split("\n")[0]
    assert "(completed, fresh, effort medium," in ran


def test_failed_override_line_wraps_the_label(monkeypatch):
    from agent.subagents import spawn as delegate_tool

    def fake(**kw):
        if kw.get("provider"):
            return json.dumps({"error": "lane down"})
        return json.dumps({"results": [{"status": "completed", "summary": "ok"}]})

    monkeypatch.setattr(delegate_tool, "delegate_task", fake)
    route = {"model": "m", "provider": "p", "label": "<@here>", "source": "global"}
    token = wcr.CURRENT_ROUTE.set(route)
    try:
        assert ah._run_child_delegate(_parent(), "goal", "fork") == ("completed", "ok")
    finally:
        wcr.CURRENT_ROUTE.reset(token)
    assert route["fell_back"].startswith("wake-model <invalid value> failed (lane down)"), route["fell_back"]


_CARD_KEYS = frozenset({"label", "wake_model", "wake_effort", "wake_model_override", "wake_effort_applied"})


def _card_key(node):
    """The card-derived key an expression reads (``x["k"]`` / ``x.get("k")``), else None."""
    import ast

    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        return node.slice.value if node.slice.value in _CARD_KEYS else None
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
            and node.args and isinstance(node.args[0], ast.Constant)):
        return node.args[0].value if node.args[0].value in _CARD_KEYS else None
    return None


def _unwrapped(tree):
    """Every f-string field that reads a card-derived key outside a ``shown(...)`` call."""
    import ast

    def is_shown(node):
        f = getattr(node, "func", None)
        return isinstance(node, ast.Call) and (getattr(f, "id", None) == "shown" or getattr(f, "attr", None) == "shown")

    bad = []
    for js in (n for n in ast.walk(tree) if isinstance(n, ast.JoinedStr)):
        for fv in (v for v in js.values if isinstance(v, ast.FormattedValue)):
            stack = [(fv.value, False)]
            while stack:
                node, wrapped = stack.pop()
                if _card_key(node) and not wrapped:
                    bad.append(f"line {fv.lineno}: {ast.unparse(fv.value)}")
                    continue
                inner = wrapped or is_shown(node)
                stack.extend((c, inner) for c in ast.iter_child_nodes(node))
    return bad


def test_every_card_derived_value_on_the_home_line_is_wrapped():
    """Walks every f-string in the wake modules: a field that reads a card-derived key
    (``label``, ``wake_model``, ``wake_effort`` and the applied override keys) must pass ``shown()``."""
    import ast
    import inspect

    for mod in (ah, wcr):
        assert _unwrapped(ast.parse(inspect.getsource(mod))) == [], mod.__name__


def test_the_wrap_walker_catches_an_unwrapped_field():
    import ast

    assert _unwrapped(ast.parse("f'x {route[\"label\"]} {shown(e.get(\"wake_effort\"))}'")) == [
        "line 1: route['label']"]
    assert _unwrapped(ast.parse("f'{_wcr.shown(entry[\"wake_model_override\"])}'")) == []


def test_failed_note_write_keeps_the_reason_on_a_complete_verdict(env):
    """#494 leftover: the note write fails, the parent's verdict is ``complete``; execute_verdict
    re-reads the stored claim, and the home's turn must still say why the override did not run it."""
    real = ah.BoomerangWakeState.update_claim

    def flaky(self, key, **kw):
        if "wake_model_fallback" in kw and kw.get("wake_model_fallback_ran"):
            raise OSError("disk full")
        return real(self, key, **kw)

    env["monkeypatch"].setattr(ah.BoomerangWakeState, "update_claim", flaky)
    tid, calls, turns = _run_with_verdict(env, "wake-model: opus", "complete", fail_override=True)
    assert len(calls) == 2 and "provider" not in calls[1]
    _surfaced(turns, f"child completed {tid}")
    _surfaced(turns, "wake-model opus failed (lane down), ran on parent claude-elr/claude-fable-5-2")
    assert "model claude-elr/claude-opus-5-5" not in turns[0].split("\n")[0]   # it did not run there


# --- t_406e8f48: the override's own fallback chain, and never a rerun on a flagship parent ------------------
# Ace, Discord 1588147975824351354: Opus on alr, then dtlr, then elr, then cpa Sol; not Fable.

_CHAIN = ["claude-alr/opus", "claude-dtlr/opus", "claude-elr/opus", "cpa/sol"]
_OPUS = "claude-opus-5-5"


@pytest.fixture
def chain_run(request, monkeypatch):
    """``run(wake_child_cfg, fake, **kw)``: one real wake under that config -> (entry, home turns)."""
    wake_env = request.getfixturevalue("env")
    monkeypatch.setitem(SLOTS, "sol", "gpt-6.2-sol")
    monkeypatch.setitem(CATALOG, "cpa", ("gpt-6.2-sol",))

    def run(wc, fake, **kw):
        monkeypatch.setattr(wcr, "_delegation_cfg", lambda: _cfg(**wc))
        return _run_entry_with(wake_env, "x", fake, **kw)
    return run


def _lanes(calls, *, ok=None, result=None):
    """A delegate_task that records ``(provider, model)`` (None, None = the parent's route) and fails on
    every lane but ``ok``."""
    def fake(**kw):
        calls.append((kw.get("provider"), kw.get("model")))
        if ok is not None and kw.get("provider") == ok[0]:
            assert kw["context"] == ah.FRESH_BRIEF and "inherit_mode" not in kw
            return json.dumps({"results": [{"status": "completed", "summary": "no verdict"}]})
        return json.dumps({"results": [result or {"status": "failed", "error": "lane down"}]})
    return fake


def test_chain_order_is_honoured_and_a_flagship_parent_is_never_rerun(chain_run):
    calls = []
    entry, turns = chain_run(dict(model="opus", fallback=_CHAIN), _lanes(calls), parent=_parent("claude-alr"))
    # the override's own route is the chain's first entry here: a route that just failed is not tried twice
    assert calls == [("claude-alr", _OPUS), ("claude-dtlr", _OPUS), ("claude-elr", _OPUS), ("cpa", "gpt-6.2-sol")]
    _surfaced(turns, f"wake-model claude-alr/{_OPUS} failed (lane down), claude-dtlr/{_OPUS} failed (lane down), "
                     f"claude-elr/{_OPUS} failed (lane down), cpa/gpt-6.2-sol failed (lane down); "
                     "not run on flagship parent claude-alr/claude-fable-5-2")
    assert len(turns) == 1 and "ran on fallback" not in turns[0]
    assert ah.BoomerangWakeState().get_claim(entry["key"])["state"] == ah.STATE_TERMINAL


def test_chain_stops_at_the_first_route_that_answers_and_the_home_hears_which(chain_run):
    calls = []
    _, turns = chain_run(dict(model="opus", fallback=_CHAIN), _lanes(calls, ok=("claude-elr",)), parent=_parent("claude-alr"))
    assert [c[0] for c in calls] == ["claude-alr", "claude-dtlr", "claude-elr"]
    _surfaced(turns, f"claude-dtlr/{_OPUS} failed (lane down), ran on fallback claude-elr/{_OPUS}")


def test_spent_chain_still_reruns_on_a_parent_that_is_not_a_flagship(chain_run):
    calls = []
    _, turns = chain_run(dict(model="opus", fallback=["cpa/sol"]), _lanes(calls), parent=_parent("claude-elr", _OPUS))
    assert calls == [("claude-elr", _OPUS), ("cpa", "gpt-6.2-sol"), (None, None)]
    _surfaced(turns, f"cpa/gpt-6.2-sol failed (lane down), ran on parent claude-elr/{_OPUS}")


def test_absent_fallback_key_is_todays_rerun_on_the_parent(chain_run):
    calls = []
    _, turns = chain_run(dict(model="opus"), _lanes(calls))
    assert calls == [("claude-elr", _OPUS), (None, None)]
    _surfaced(turns, "wake-model opus failed (lane down), ran on parent claude-elr/claude-fable-5-2")


@pytest.mark.parametrize("bad, why", [
    ("cpa/opsu", "unknown"), ("claude-dtlr/sol", "gpt-6.2-sol on claude-dtlr"), (7, "unreadable"), ("inherit", "names no model"),
    ("claude-dtlr/fable", "flagship"), ("fable", "flagship"),
])
def test_unusable_or_flagship_entry_is_skipped_with_one_warning(chain_run, caplog, bad, why):
    calls = []
    with caplog.at_level(logging.WARNING, logger=wcr.logger.name):
        chain_run(dict(model="opus", fallback=[bad, "cpa/sol"]), _lanes(calls, ok=("cpa",)))
    assert calls == [("claude-elr", _OPUS), ("cpa", "gpt-6.2-sol")]
    [line] = [r.getMessage() for r in caplog.records if r.name == wcr.logger.name]
    assert why in line and (str(bad) in line or bad == 7)


@pytest.mark.parametrize("fallback", [[], "cpa/sol", ["fable"]])
def test_a_set_key_with_no_usable_entry_still_keeps_the_flagship_out(chain_run, fallback):
    calls = []
    _, turns = chain_run(dict(model="opus", fallback=fallback), _lanes(calls))
    assert calls == [("claude-elr", _OPUS)]
    _surfaced(turns, "not run on flagship parent claude-elr/claude-fable-5-2")


def test_unusable_override_starts_on_the_chain_not_on_the_flagship_parent(chain_run):
    calls = []
    _, turns = chain_run(dict(model="opsu", fallback=["cpa/sol"]), _lanes(calls, ok=("cpa",)))
    assert calls == [("cpa", "gpt-6.2-sol")]
    _surfaced(turns, "wake-model opsu not usable (")
    _surfaced(turns, "ran on fallback cpa/gpt-6.2-sol")


def test_unusable_override_and_chain_are_surfaced_without_a_child(chain_run):
    """A provider routing filter makes every model override unusable: no child, and the home hears it."""
    calls = []
    _, turns = chain_run(dict(model="opus", fallback=_CHAIN), _lanes(calls), routing={"data_collection": "deny"})
    assert calls == []
    _surfaced(turns, f"wake-model opus not usable ({_FILTERED}); not run on flagship parent claude-elr/claude-fable-5-2")


def test_an_effort_override_that_fails_walks_the_chain_too(chain_run):
    calls = []
    chain_run(dict(effort="low", fallback=["cpa/sol"]), _lanes(calls))
    assert calls == [(None, None), ("cpa", "gpt-6.2-sol")]


def test_an_interrupted_chain_is_not_walked_a_second_time(chain_run):
    calls = []
    chain_run(dict(model="opus", fallback=["cpa/sol"]), _lanes(calls, result={"status": "interrupted", "interrupt_message": "watchdog"}))
    assert [c[0] for c in calls] == ["claude-elr", "cpa"]


def test_an_operator_stop_ends_the_child_with_no_fallback(chain_run):
    from gateway.run import _INTERRUPT_REASON_STOP

    calls = []
    chain_run(dict(model="opus", fallback=_CHAIN), _lanes(calls, result={"status": "interrupted", "interrupt_message": _INTERRUPT_REASON_STOP}))
    assert len(calls) == 1


def test_citation_retry_runs_on_the_chain_route_that_answered(chain_run, monkeypatch):
    """The retry of a refused verdict stays on the fallback that gave it, never on the flagship parent."""
    results = iter([{"citation_refused": "cite it"}])
    real = ah.execute_verdict
    monkeypatch.setattr(ah, "execute_verdict", lambda *a, **k: next(results, None) or real(*a, **k))
    calls = []
    chain_run(dict(model="opus", fallback=["cpa/sol"]), _lanes(calls, ok=("cpa",)))
    assert [c[0] for c in calls] == ["claude-elr", "cpa", "cpa"]


@pytest.fixture
def recorded():
    """The wake's record of what ran, as ``run_queued`` opens it."""
    from gateway import kanban_wake_queue as wq

    token = wq.CHILD_RUN.set(wq.ChildRun())
    yield
    wq.CHILD_RUN.reset(token)


@pytest.mark.parametrize("fallback", [_CHAIN, None])
def test_a_safety_refusal_ends_the_chain(chain_run, recorded, fallback):
    """t_c5b7a0f1, house rule (Discord 1555798701384007701, 1588115356671545405): the owner moves a refused job to
    another route by hand; no chain and no rerun on the chat's model does."""
    calls = []
    refused = {"status": "failed", "failure_reason": "content_policy_blocked", "summary": "blocked", "api_calls": 1, "model": _OPUS}
    wc = dict(model="opus", **({"fallback": fallback} if fallback else {}))
    entry, turns = chain_run(wc, _lanes(calls, result=refused), parent=_parent("claude-alr", _OPUS))
    assert calls == [("claude-alr", _OPUS)]
    assert turns == [entry["wake_text"]]
    claim = ah.BoomerangWakeState().get_claim(entry["key"])
    assert claim["outcome"] == "failed" and claim["child_route"] == f"claude-alr/{_OPUS}"
    assert claim["reason"].startswith(f"child refused by the model provider's safety filter on claude-alr/{_OPUS}; ")


def test_the_line_names_the_route_the_chats_own_list_moved_the_helper_to(chain_run, recorded):
    calls = []
    moved = {"status": "failed", "error": "lane down", "api_calls": 2,
             "route": {"provider": "cpa", "model": "gpt-6.2-sol", "fallback_activated": True}}

    def fake(**kw):
        calls.append(kw.get("provider"))
        return json.dumps({"results": [{"status": "failed", "error": "lane down"} if kw.get("provider") else moved]})
    _, turns = chain_run(dict(model="opus", fallback=["claude-dtlr/opus"]), fake, parent=_parent("claude-alr", _OPUS))
    assert calls == ["claude-alr", "claude-dtlr", None]
    _surfaced(turns, f", ran on parent claude-alr/{_OPUS} and then on cpa/gpt-6.2-sol")


@pytest.mark.parametrize("model, retried", [("gpt-6.2-sol", False), ("gpt-6.2-sol", True), ("team\\1q\\d", False)])
def test_the_line_of_a_finished_read_names_the_route_it_was_moved_to(chain_run, recorded, monkeypatch, model, retried):
    """The verdict is applied on a reloaded claim, and after a citation retry on another: the note survives both.
    A model id is text, never a regex template."""
    refusals = iter(["cite it"] if retried else [])
    monkeypatch.setattr(ah, "_citation_refusal", lambda *_a: next(refusals, None))
    calls = []

    def fake(**kw):
        calls.append(kw.get("provider"))
        if kw.get("provider"):
            return json.dumps({"results": [{"status": "failed", "error": "lane down"}]})
        nonce = re.search(r"nonce=([0-9a-f]+)", kw["goal"]).group(1)
        return json.dumps({"results": [{
            "status": "completed", "summary": _verdict({"verdict_nonce": nonce}, "complete", summary="read"), "api_calls": 2,
            "route": {"provider": "cpa", "model": model, "fallback_activated": True}}]})
    _, turns = chain_run(dict(model="opus", fallback=["claude-dtlr/opus"]), fake, parent=_parent("claude-alr", _OPUS))
    assert calls == ["claude-alr", "claude-dtlr", None, None][:4 if retried else 3]
    assert "child completed" in turns[0]
    _surfaced(turns, f", ran on parent claude-alr/{_OPUS} and then on cpa/{model}")
