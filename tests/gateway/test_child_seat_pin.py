"""A chat pinned to one seat gives that pin to a child only when the child runs the pin's model, and a board-wake
child that failed posts no "Subagent failed" line: its dispatcher reruns the work or reports it (t_afe3da49).

12-31 03:18: a chat pinned to claude-alx-27 for Fable sent an Opus wake child on that seat. The relay answered
``fable_reserved``, the wake was handled on the parent, and the chat was told to pick another model.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent.fable_seat_route import lane_for_child
from agent.subagents import config as child_config
from agent.subagents import progress
from agent.subagents.child_run import DETACHED_FROM_PARENT_TURN
from gateway import kanban_boomerang_wake as wake
from gateway import kanban_wake_child_route as wcr

pytestmark = pytest.mark.usefixtures("claude_lane_table")

SEAT, FABLE, OPUS = "claude-alx-27", "claude-fable-5-2", "claude-opus-5-6"
SEATS = ("claude-alx-27", "claude-apx-3", "claude-bpx-4", "custom:claude-alx-27")
SEAT_COPY = ("Claude ALX-27 (sub#27 relay pin via claude-alr), Seat R rejected the request and retrying won't help. Pick "
             "another model with /model, or check the details in `~/.hermes/logs/agent.log`.\n\nProvider said: HTTP 503: "
             '{"error":"pinned sub unavailable: fable_reserved; a pinned request is never re-routed"}')


@pytest.fixture(autouse=True)
def _home(monkeypatch):
    """A home whose every lane lists both models, with the Studio's alias rows and no seat reserved."""
    from hermes_cli import kanban_provider_health, model_registry, model_switch

    rows = {slot: model_switch.DirectAlias(model=slot, provider="claude-alr", base_url="") for slot in ("opus", "fable")}
    monkeypatch.setattr(model_registry, "slot_view", lambda: {"opus": OPUS, "fable": FABLE})
    monkeypatch.setattr(model_registry, "catalog_for", lambda *_a, **_k: (OPUS, FABLE))
    monkeypatch.setattr(model_switch, "_load_direct_aliases", lambda *_a: (rows, True))
    monkeypatch.setattr(kanban_provider_health, "seat_fable_reserved", lambda *_a: False)
    monkeypatch.setattr(wcr, "_delegation_cfg", lambda: {})
    monkeypatch.setattr(wcr, "read_provider_routing", lambda: None)
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", lambda p, **_k: {"provider": p})
    monkeypatch.setattr(child_config, "_runtime_provider_credentials", lambda v, *_a: dict(v))
    return rows


def _parent(lane, model=FABLE, **extra):
    return SimpleNamespace(**{"provider": lane, "requested_provider": lane, "model": model, "session_id": "home",
                              "base_url": "", "api_mode": "anthropic_messages", **extra})


def _delegate(lane, model):
    return child_config._resolve_delegation_credentials({"model": model}, _parent(lane))["provider"] or lane


#: Every way a child gets a model of its own while its lane comes from the parent. A new one belongs here.
CHILD_ROUTES = {
    "wake slot": lambda lane: wcr.resolve_route("opus", lane, source="global", parent=_parent(lane))["provider"],
    "wake model id": lambda lane: wcr.resolve_route(OPUS, lane, source="global", parent=_parent(lane))["provider"],
    "wake fallback entry": lambda lane: wcr.resolve_route("opus", lane, source="fallback", parent=_parent(lane))["provider"],
    # The cold parent already runs Opus elsewhere; the lane it is read against is still the chat's Fable pin.
    "wake slot, cold parent": lambda lane: wcr.resolve_route(
        "opus", lane, source="global", parent=_parent("claude-alr", OPUS, _wake_home_model=FABLE))["provider"],
    "cold wake": lambda lane: wcr.cold_route(FABLE, {"provider": lane}, None)[1]["provider"],
    "delegate_task model": lambda lane: _delegate(lane, OPUS),
}


@pytest.mark.parametrize("seat", SEATS)
@pytest.mark.parametrize("route", CHILD_ROUTES.values(), ids=CHILD_ROUTES)
def test_no_child_keeps_a_seat_pin_made_for_another_model(route, seat):
    assert route(seat) == "claude-alr"
    assert route("claude-dtlr") == "claude-dtlr"   # a pool is no pin: the child stays on its parent's


def test_a_child_on_the_pins_own_model_keeps_the_seat():
    assert wcr.resolve_route("fable", SEAT, source="global", parent=_parent(SEAT))["provider"] == SEAT
    assert _delegate(SEAT, FABLE) == SEAT
    assert child_config._resolve_delegation_credentials({}, _parent(SEAT))["provider"] is None   # no model named: inherits
    assert lane_for_child(SEAT, "fable", FABLE) == SEAT   # a slot is its model


def test_a_seat_the_operator_names_is_kept():
    assert wcr.resolve_route(f"{SEAT}/opus", "claude-alr", source="global", parent=_parent("claude-alr"))["provider"] == SEAT
    cfg = {"boomerang": {"wake_child": {"provider": SEAT}}}
    assert wcr.resolve_route("opus", "claude-alr", delegation_cfg=cfg, parent=_parent("claude-alr"))["provider"] == SEAT


def test_with_no_alias_the_child_takes_the_seats_family_pool(_home):
    _home.clear()
    assert [lane_for_child(seat, FABLE, OPUS) for seat in SEATS] == ["claude-alr", "claude-apr", "claude-bpr", "claude-alr"]


def test_a_chat_on_its_own_endpoint_is_on_no_seat_whatever_its_lane_is_called(monkeypatch):
    monkeypatch.setattr("agent.fable_seat_route._lane_endpoint", lambda *_a: "http://127.0.0.1:1/seat/v1")
    for url, moved_to in (("http://127.0.0.1:1/seat", "claude-alr"), ("http://127.0.0.1:2/mine", None)):
        parent = _parent(SEAT, base_url=url)
        assert child_config._resolve_delegation_credentials({"model": OPUS}, parent)["provider"] == moved_to
        runtime = {"provider": SEAT, "requested_provider": SEAT, "base_url": url, "api_mode": "anthropic_messages"}
        ran_on = wcr.cold_route(FABLE, runtime, None)[1]
        assert ran_on == ({"provider": moved_to} if moved_to else runtime)
    # The seat lists Fable only and is held for it: neither says anything of the chat's own endpoint.
    monkeypatch.setattr("hermes_cli.model_registry.catalog_for", lambda *_a, **_k: (FABLE,))
    monkeypatch.setattr("hermes_cli.kanban_provider_health.seat_fable_reserved", lambda *_a: True)
    assert wcr.cold_route(FABLE, runtime, None)[1] == runtime


@pytest.mark.parametrize("filters", [{"provider_data_collection": "deny"}, {"providers_allowed": ["Anthropic"]}])
def test_a_child_nobody_gave_a_provider_never_loses_its_parents_routing_filters(filters):
    creds = child_config._resolve_delegation_credentials({"model": OPUS}, _parent(SEAT, **filters))
    assert creds["provider"] is None   # a provider of its own would reset them


@pytest.mark.parametrize("own_endpoint", [False, True])
@pytest.mark.parametrize("cold", [False, True])
def test_a_wake_override_reads_the_seat_of_a_providers_entry(monkeypatch, _home, cold, own_endpoint):
    """Such an entry resolves to ``provider="custom"``; the seat's name is only in ``requested_provider``."""
    _home.clear()
    monkeypatch.setattr("agent.fable_seat_route._lane_endpoint", lambda *_a: "http://127.0.0.1:1/seat/v1")
    monkeypatch.setattr(wcr, "wake_child_cfg", lambda *_a: {"model": "opus"})
    monkeypatch.setattr(wcr, "resolve_route", lambda _value, lane, **_kw: {"provider": lane})
    url = "http://127.0.0.1:2/mine" if own_endpoint else "http://127.0.0.1:1/seat"
    parent = _parent("custom", requested_provider=SEAT, base_url=url)
    if cold:
        runtime = {k: getattr(parent, k) for k in ("provider", "requested_provider", "base_url", "api_mode")}
        monkeypatch.setattr("run_agent.AIAgent", lambda **kw: SimpleNamespace(**kw))
        monkeypatch.setattr("gateway.channel_pin.fallback_chain_for_source", lambda *_a: None)
        runner = SimpleNamespace(_resolve_session_agent_runtime=lambda **_kw: (FABLE, runtime))
        parent = wake._db_parent(runner, SimpleNamespace(origin=None, session_key="k", session_id="home"))
        assert parent.session_id == "home"
    assert wake._wake_route({}, parent)["provider"] == ("custom" if own_endpoint else SEAT)


def test_a_model_only_delegation_is_checked_on_the_lane_it_will_run_on(monkeypatch):
    """The seat lists Fable only: the check must not refuse a model the child's own lane serves."""
    from agent.subagents import spawn
    from hermes_cli import model_registry

    checked = []
    monkeypatch.setattr(child_config, "_load_config", dict)
    monkeypatch.setattr(model_registry, "unpinned_lane_refusal", lambda _model, lane: checked.append(lane) or "stop here")
    for lane in (SEAT, "claude-dtlr"):
        assert "stop here" in spawn._delegate_task_impl(goal="read the card", model=OPUS, parent_agent=_parent(lane))
    assert checked == ["claude-alr", "claude-dtlr"]


# --- the chat line ---------------------------------------------------------------------------------


def _finish_a_failed_child(parent):
    relay = progress._build_child_progress_callback(0, "Handle this kanban card event", parent)
    relay("subagent.complete", preview=SEAT_COPY[:160], status="failed", summary=SEAT_COPY, failure_reason="pin_refused")


def test_a_failed_wake_child_posts_no_line_and_any_other_failed_child_does():
    events: list = []
    parent = _parent(SEAT, tool_progress_callback=lambda event, *_a, **kw: events.append(kw))
    token = DETACHED_FROM_PARENT_TURN.set(parent)
    try:
        _finish_a_failed_child(parent)
    finally:
        DETACHED_FROM_PARENT_TURN.reset(token)
    _finish_a_failed_child(parent)
    assert [kw["status"] for kw in events] == ["failed", "failed"]   # both still reach the agents view
    assert [progress.renders_failure_notice(kw) for kw in events] == [False, True]


def test_a_real_failed_childs_line_gives_the_reason_and_never_its_seat():
    """Through the runner every delegate_task child uses: its event must carry the classified reason."""
    from agent.subagents.spawn import _run_single_child
    from tests.tools.test_delegate_output_schema import _StubChild, _StubParent

    lines: list = []
    parent = _StubParent()
    parent.session_id = "home"
    parent._delegate_spinner = SimpleNamespace(print_above=lines.append)
    child = _StubChild([])
    child.run_conversation = lambda **_kw: {"final_response": SEAT_COPY, "failed": True, "completed": False,
                                            "error": SEAT_COPY, "failure_reason": "pin_refused", "messages": []}
    child.tool_progress_callback = progress._build_child_progress_callback(0, "read the card", parent)
    assert _run_single_child(0, "read the card", child, parent)["status"] == "failed"
    (line,) = [text for text in lines if "Subagent failed" in text]
    assert "pinned seat is keeping the rest of its week for Fable. Details: /agents." in line
    assert not any(word in line for word in ("ALX", "sub#27", "/model", "smaller task"))


def test_the_wake_line_gives_the_reason_in_plain_words(monkeypatch):
    from agent.subagents import spawn

    results = [{"status": "failed", "summary": SEAT_COPY, "failure_reason": "pin_refused"},
               {"status": "completed", "summary": "read it"}]
    monkeypatch.setattr(spawn, "delegate_task", lambda **_kw: json.dumps({"results": [results.pop(0)]}))
    route = {"model": OPUS, "provider": "claude-alr", "label": "opus", "source": "global"}
    token = wcr.CURRENT_ROUTE.set(route)
    try:
        assert wake._run_child_delegate(_parent(SEAT), "goal", wake.MODE_FRESH) == ("completed", "read it")
    finally:
        wcr.CURRENT_ROUTE.reset(token)
    assert route["fell_back"] == ("wake-model opus failed (pinned seat is keeping the rest of its week for Fable), "
                                  f"ran on parent {SEAT}/{FABLE}")
