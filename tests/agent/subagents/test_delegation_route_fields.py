"""Route fields a delegation backend returns: ``service_tier`` is checked like ``/fast`` and survives child
construction, an unknown ``reasoning_effort`` refuses that task, and a backend-routed result reports what the
child actually ran on. Real ``delegate_task``, real credential resolution and tier gates; only the child's
construction and run are stubbed where a test reads what they were handed.

Tier behaviour ported from #140614 (per-task speed tiers, unsupportedpastels).
"""

import json
import threading
from unittest.mock import MagicMock, patch

import pytest

from agent.delegation_provider import DelegationProvider

CODEX = {"base_url": "https://chatgpt.com/backend-api/codex", "api_key": "codex-key", "model": "gpt-6-astra"}
LOCAL = {"base_url": "http://127.0.0.1:8080/v1", "api_key": "k", "model": "qwen3-local"}


class _Backend(DelegationProvider):
    """Answers task ``index`` with ``routes[index]``."""

    def __init__(self, routes):
        self.routes = routes

    @property
    def name(self):
        return "route-fields"

    def route_task(self, task, config):
        route = self.routes[task["index"]]
        return dict(config) if route is None else dict(route)


def _parent(request_overrides=None):
    parent = MagicMock()
    parent.base_url, parent.api_key, parent.provider = "https://openrouter.ai/api/v1", "parent-key", "openrouter"
    parent.api_mode, parent.model, parent.platform = "chat_completions", "anthropic/claude-sonnet-4", "cli"
    parent.request_overrides = request_overrides or {}
    parent.service_tier = parent.request_overrides.get("service_tier")
    parent.reasoning_config = {"enabled": True, "effort": "medium"}
    parent.providers_allowed = parent.providers_ignored = parent.providers_order = parent.provider_sort = None
    parent._session_db, parent._delegate_depth, parent._active_children = None, 0, []
    parent._active_children_lock = threading.Lock()
    parent._fallback_chain = []
    parent.provider_require_parameters = parent.provider_data_collection = None
    parent._print_fn = parent.tool_progress_callback = parent.thinking_callback = None
    return parent


def _construct(**kwargs):
    child = MagicMock()
    child.request_overrides = dict(kwargs.get("request_overrides") or {})
    child.provider, child.model = kwargs.get("provider"), kwargs.get("model")
    child.reasoning_config, child.service_tier = kwargs.get("reasoning_config"), kwargs.get("service_tier")
    return child


def _spawn(routes, *, cfg=None, parent=None, construct=_construct, provider=None):
    """``(tool result, [AIAgent kwargs], [built children])`` for one task per route."""
    ran = {}

    def run(task_index, goal, child=None, parent_agent=None, **_kw):  # the fork's path starts each child here
        ran[task_index] = child
        return {"task_index": task_index, "status": "completed", "summary": "built", "api_calls": 0}

    with (
        patch("agent.subagents.config._load_config", return_value=cfg or {}),
        patch("agent.subagents.routes._active_provider", return_value=provider or _Backend(routes)),
        patch("run_agent.AIAgent", side_effect=construct) as agent,
        patch("agent.subagents.spawn._run_single_child", side_effect=run),
    ):
        from agent.subagents.spawn import delegate_task
        result = json.loads(delegate_task(tasks=[{"goal": f"task number {i}"} for i in range(len(routes))],
                                          parent_agent=parent or _parent()))
    if "results" in result:
        refused = [entry for entry in result["results"] if entry["status"] == "error"]
        result = {"status": "built", **({"refused": refused} if refused else {})}
    children = [ran[i] for i in sorted(ran)]
    return result, [call.kwargs for call in agent.call_args_list], children


def test_route_tier_reaches_the_child_and_its_sibling_keeps_the_default():
    result, (fast, plain), _ = _spawn([{**CODEX, "service_tier": "fast"}, None])
    assert result == {"status": "built"}
    assert fast["request_overrides"]["service_tier"] == "priority" and fast["service_tier"] == "priority"
    assert "service_tier" not in plain["request_overrides"] and plain.get("service_tier") is None


@pytest.mark.parametrize("route, needle", [
    ({**LOCAL, "service_tier": "fast"}, "not available"),  # a local route has no fast tier: never a silent normal
    ({**CODEX, "service_tier": "turbo"}, "turbo"),
    ({**CODEX, "service_tier": "auto"}, "auto"),  # bounded windows are per user turn, meaningless for a child
])
def test_a_tier_the_route_does_not_offer_refuses_that_task_and_its_sibling_runs(route, needle):
    from agent.subagents.live_log import _manifest_path

    result, built, (sibling,) = _spawn([route, None])
    (refused,) = result["refused"]
    assert refused["task_index"] == 0 and needle in refused["error"] and len(built) == 1
    # The batch manifest shows the refusal beside the sibling that ran.
    manifest = json.loads(_manifest_path(sibling._delegation_id, None).read_text(encoding="utf-8"))
    assert [t["status"] for t in manifest["tasks"]] == ["error", "completed"]


@pytest.mark.parametrize("account_offers, expected", [(False, None), (True, "ultrafast"), (None, "ultrafast")])
def test_ultrafast_follows_the_codex_account_like_the_fast_command(account_offers, expected):
    """The Codex backend serves another tier to a plan without ultrafast; refuse unless the account lists it."""
    with patch("agent.codex_service_tiers.codex_account_offers_tier", return_value=account_offers):
        result, built, _ = _spawn([{**CODEX, "model": "gpt-6.1-sol", "service_tier": "ultrafast"}])
    if expected is None:
        assert "not available" in result["error"] and built == []
    else:
        assert built[0]["request_overrides"]["service_tier"] == expected


def test_ultrafast_is_checked_against_the_routes_own_account():
    """A backend's Codex route may carry another account's key: the ultrafast entitlement is read for that key,
    never the profile's stored login."""
    seen = []

    def offers(model, tier, *, base_url=None, access_token=None):
        seen.append(access_token)
        return access_token == "routed-account-key"

    with patch("agent.codex_service_tiers.codex_account_offers_tier", side_effect=offers):
        result, built, _ = _spawn([{**CODEX, "api_key": "routed-account-key", "model": "gpt-6.1-sol",
                                    "service_tier": "ultrafast"}])
    assert seen == ["routed-account-key"]
    assert result == {"status": "built"} and built[0]["request_overrides"]["service_tier"] == "ultrafast"


def test_route_tier_survives_a_provider_extra_body_merged_at_construction():
    """Child setup can merge a custom provider's extra_body (carrying its own tier) after the route's overrides."""
    def construct(**kwargs):
        child = _construct(**kwargs)
        child.request_overrides = {**child.request_overrides, "extra_body": {"service_tier": "priority", "x": 1}}
        return child

    parent = _parent(request_overrides={"service_tier": "priority"})
    _, _, (child,) = _spawn([{**CODEX, "service_tier": "normal"}], parent=parent, construct=construct)
    assert child.request_overrides == {"extra_body": {"x": 1}}
    assert parent.request_overrides == {"service_tier": "priority"}  # the parent is untouched


def test_default_backend_never_reads_a_tier_from_the_delegation_section():
    """``service_tier`` is not a delegation-section key: the default route stays exactly today's."""
    from agent.delegation_registry import get_active_provider
    result, (child,), _ = _spawn([None], cfg={**CODEX, "service_tier": "fast"}, provider=get_active_provider({}))
    assert result == {"status": "built"}
    assert child.get("service_tier") is None and "service_tier" not in child["request_overrides"]


def test_unknown_route_reasoning_effort_refuses_the_task_never_the_parents_level():
    result, built, _ = _spawn([{**LOCAL, "reasoning_effort": "hgih"}, None])
    (refused,) = result["refused"]
    assert "hgih" in refused["error"] and "xhigh" in refused["error"] and len(built) == 1


def test_the_delegation_sections_own_effort_keeps_its_warn_and_inherit_rule():
    """A backend that falls back to ``dict(config)`` carries the config's value; config behaviour is unchanged."""
    result, (child,), _ = _spawn([None], cfg={"reasoning_effort": "hgih"})
    assert result == {"status": "built"} and child["reasoning_config"] == {"enabled": True, "effort": "medium"}


def test_labelled_route_result_reports_what_the_child_ran_on():
    from agent.subagents.child_run import _SchemaOutcome, _build_result_entry, _fabricated_entry

    _, _, (deep, local) = _spawn([{**CODEX, "reasoning_effort": "high", "service_tier": "fast", "label": "deep"},
                                  {**LOCAL, "reasoning_effort": "none", "label": "local"}])
    entry = _build_result_entry(deep, {"final_response": "ok", "completed": True}, 0, 1.0,
                                _SchemaOutcome(None, None, [], 0))
    assert entry["route"] == {"backend": "route-fields", "label": "deep", "provider": "openai-codex",
                              "model": "gpt-6-astra", "reasoning_effort": "high", "service_tier": "fast"}
    assert _fabricated_entry(1, "error", "boom", local)["route"] == {
        "backend": "route-fields", "label": "local", "provider": "custom", "model": "qwen3-local",
        "reasoning_effort": "none", "service_tier": "normal"}


def test_every_backend_routed_result_names_its_backend_and_the_default_keeps_its_shape():
    """An unlabelled backend route still reports its backend and what ran; the default backend's children leave the
    result entry exactly as before."""
    from agent.delegation_registry import get_active_provider
    from agent.subagents.child_run import _SchemaOutcome, _build_result_entry

    def entry_of(child):
        return _build_result_entry(child, {"final_response": "ok", "completed": True}, 0, 1.0,
                                   _SchemaOutcome(None, None, [], 0))

    _, _, (routed,) = _spawn([{**LOCAL, "reasoning_effort": "high"}])
    assert entry_of(routed)["route"] == {"backend": "route-fields", "provider": "custom", "model": "qwen3-local",
                                         "reasoning_effort": "high", "service_tier": "normal"}
    _, _, (plain,) = _spawn([None], cfg=LOCAL, provider=get_active_provider({}))
    assert "route" not in entry_of(plain)


def test_an_inherited_fast_tier_is_reported_as_what_ran():
    """An empty backend route inherits the parent's request settings, fast tier included: the report says fast."""
    from agent.subagents.child_run import _SchemaOutcome, _build_result_entry

    _, _, (child,) = _spawn([{"label": "inherit"}], parent=_parent(request_overrides={"service_tier": "priority"}))
    entry = _build_result_entry(child, {"final_response": "ok", "completed": True}, 0, 1.0,
                                _SchemaOutcome(None, None, [], 0))
    assert entry["route"]["service_tier"] == "fast"


@pytest.mark.parametrize("event, start_reason, why", [
    ({"head_label": "provider overloaded", "reason_label": "provider overloaded"}, None, "provider overloaded"),
    (None, "no working API key or login", "no working API key or login"),
    # A walk of two hops, and one that began at start-up: the child's own model was left for the first reason.
    ({"old_provider": "b", "old_model": "m2", "head_label": "connection dropped", "reason_label": "connection dropped",
      "first_hop": {"old_provider": "a", "old_model": "m1", "reason_label": "rate limit"}}, None, "rate limit"),
    ({"head_label": "connection dropped"}, "no working API key or login", "no working API key or login"),
])
def test_a_child_on_fallback_reports_its_reason_on_every_route(event, start_reason, why):
    """The default backend's child too, and the background completion the parent reads says it."""
    from agent.completion_notices.rendering import _format_async_delegation
    from agent.delegation_registry import get_active_provider
    from agent.subagents.child_run import _SchemaOutcome, _build_result_entry

    _, _, (labelled,) = _spawn([{**LOCAL, "label": "local"}])
    _, _, (plain,) = _spawn([None], cfg=LOCAL, provider=get_active_provider({}))
    for child in (labelled, plain):
        child.provider, child.model, child._fallback_activated = "openrouter", "backup-model", True
        child._last_fallback_event, child._init_fallback_reason = event, start_reason
        entry = _build_result_entry(child, {"final_response": "ok", "completed": True}, 0, 1.0,
                                    _SchemaOutcome(None, None, [], 0))
        route = entry["route"]
        assert (route["model"], route["fallback_activated"], route["fallback_reason"]) == ("backup-model", True, why)
        notice = _format_async_delegation({"delegation_id": "d1", "is_batch": True, "goals": ["g"], "results": [entry]})
        assert f"Ran on a fallback model, openrouter/backup-model: {why}." in notice


@pytest.mark.parametrize("labelled", [False, True])
def test_a_child_built_on_a_backup_reports_why_its_own_provider_was_left(labelled):
    """The child's own login failed before it was built: no switch ever happens on the child itself."""
    from agent.delegation_registry import get_active_provider
    from agent.subagents.child_run import _SchemaOutcome, _build_result_entry
    from hermes_cli.auth import AuthError

    def resolve(requested=None, **_kw):
        if requested == "own":
            raise AuthError("k-secret expired", code="refresh_failed", relogin_required=True)
        return {"provider": requested, "api_key": "backup-key-1", "base_url": "https://example.invalid/v1", "api_mode": "chat_completions"}

    cfg = {"provider": "own", "model": "own-model", "fallback_providers": [{"provider": "backup", "model": "backup-model"}]}
    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve):
        _, _, (child,) = (_spawn([{**cfg, "label": "own"}]) if labelled
                          else _spawn([None], cfg=cfg, provider=get_active_provider({})))
    child._last_fallback_event = child._init_fallback_reason = None
    route = _build_result_entry(child, {"final_response": "ok", "completed": True}, 0, 1.0,
                                _SchemaOutcome(None, None, [], 0))["route"]
    assert (route["provider"], route["model"], route["fallback_activated"]) == ("backup", "backup-model", True)
    assert route["fallback_reason"] == "its login expired or was revoked"


@pytest.mark.parametrize("at_dispatch, in_unit, reported", [
    ({"_spawn_fallback_reason": "its login expired or was revoked"}, None, "its login expired or was revoked"),
    # Its constructor left the recorded route at dispatch: the unit builds that route again, and it may start now.
    ({"_init_fallback_reason": "its client could not start"}, None, ""),
    ({}, "login failed", ""),  # the unit runs the recorded route, whatever its own second lookup met
])
def test_a_background_unit_keeps_the_reason_recorded_at_dispatch(at_dispatch, in_unit, reported):
    """A unit in its own process rebuilds the child from the recorded route, which names only the backup."""
    from types import SimpleNamespace

    from agent.subagents.results import _build_child_preserving_parent_tools
    from tools.delegate_tool_routing import persist_task_route, recover_route_parent

    built = SimpleNamespace(model="m", provider="backup", api_mode="chat_completions", base_url="https://example.invalid/v1",
                            _fallback_chain=[], request_overrides={}, **at_dispatch)
    route, ref = persist_task_route(built, {}, {}, source="delegation-default")
    runtime = {"provider": "backup", "api_key": "k", "base_url": "https://example.invalid/v1"}
    with patch("gateway.run._resolve_runtime_agent_kwargs_for_provider", return_value=runtime):
        view = recover_route_parent(SimpleNamespace(base_url="", api_key=None), json.loads(json.dumps(route)), credential_ref=ref)
    with patch("agent.subagents.spawn._build_child_agent", return_value=SimpleNamespace()):
        child = _build_child_preserving_parent_tools(parent_agent=view, fallback_reason=in_unit)
    assert child._spawn_fallback_reason == reported
