"""Non-secret per-task boomerang route policy for existing delegation records."""
from __future__ import annotations

import copy
from dataclasses import replace

from agent.subagents.auth_lock_retry import with_auth_lock_retry
from tools.async_delegation_store import _carries_credential, persistable_fallback_chain, redact_url
from tools.delegate_tool_fork import DISPATCH_REFUSAL, recovered_fork_parent
from utils.urls import is_unrouted_base_url

_ROUTING_FILTERS = frozenset({"providers_allowed", "providers_ignored", "providers_order", "provider_sort",
                             "provider_require_parameters", "provider_data_collection"})


def _virtual_endpoint(provider, endpoint):
    if provider == "moa":
        return endpoint == "moa://local"
    from providers import get_provider_profile
    profile = get_provider_profile(provider)
    if profile is None or profile.auth_type != "external_process":
        return False
    from urllib.parse import urlsplit
    own = urlsplit(profile.base_url)
    selected = urlsplit(endpoint)
    return (own.scheme in ("acp", "acp+tcp") and selected.scheme == own.scheme
            and bool(selected.hostname) and not selected.query and not selected.fragment)


def _validate_policy(route):
    """Validate before credential lookup; empty is resolved-disabled, None is not."""
    chain = route.get("fallback_chain")
    if (_carries_credential(route) or not isinstance(chain, list)
            or not isinstance(route.get("request_overrides", {}), dict)
            or not isinstance(route.get("routing_filters", {}), dict)
            or set(route.get("routing_filters", {})) - _ROUTING_FILTERS):
        raise ValueError("boomerang routing-unavailable: invalid persisted policy")
    for rung in chain:
        if (not isinstance(rung, dict)
                or not isinstance(rung.get("provider"), str) or not rung["provider"].strip()
                or not isinstance(rung.get("model"), str) or not rung["model"].strip()):
            raise ValueError("boomerang routing-unavailable: invalid persisted policy")
    for item in [route, *chain]:
        endpoint = item.get("base_url")
        if endpoint is not None:
            from urllib.parse import urlsplit
            try:
                parsed = urlsplit(endpoint) if isinstance(endpoint, str) else None
                valid = parsed and parsed.hostname and not parsed.fragment and (
                    parsed.scheme in ("http", "https") or _virtual_endpoint(item.get("provider"), endpoint))
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("boomerang routing-unavailable: invalid persisted policy endpoint")



def persist_route(agent):
    captured = getattr(agent, "_boomerang_parent_route", None)
    route = copy.deepcopy(captured) if isinstance(captured, dict) else {"source": "parent", "model": agent.model,
             "provider": getattr(agent, "requested_provider", None) or agent.provider,
             "api_mode": agent.api_mode,
             "base_url": agent.base_url,
             "fallback_chain": copy.deepcopy(agent._fallback_chain),
             "request_overrides": copy.deepcopy(getattr(agent, "request_overrides", {}) or {})}
    # Constructor normalization resolves symbolic/legacy policy. Never persist its input
    # (for example "auto") as though it were an already selected list of lanes.
    effective_chain = getattr(agent, "_fallback_chain", None)
    original_chain = effective_chain if isinstance(effective_chain, list) else route["fallback_chain"] or []
    route["fallback_chain"] = persistable_fallback_chain(original_chain) or []
    if len(route["fallback_chain"]) != len(original_chain):
        raise ValueError("boomerang routing-unavailable: fallback credentials need symbolic references")
    # Headers may contain opaque secrets whose spelling no generic scrubber can recognize.
    overrides = route["request_overrides"]
    if overrides.get("extra_headers"):
        raise ValueError("boomerang routing-unavailable: request headers require live credential resolution")
    overrides.pop("extra_headers", None)
    if _carries_credential(route):
        raise ValueError("boomerang routing-unavailable: route policy contains credentials")
    _validate_policy(route)
    return route


def _no_address(provider):
    return (f"provider {provider} has no address in this process right now, so the subagent could "
            "not start; use another provider, or retry when the lane is back")


def unrouted_refusal(durable_spec):
    """Why a unit cannot run in its own process, or None: a task's lane had no address when its child was built.

    A provider plugin answers ``http://127.0.0.1:1/unrouted-<lane>`` for such a lane. The unit's process resolves the
    lane itself, and :func:`recover_route_parent` refuses any other address than the recorded one. A route that records
    no address (:func:`persist_task_route`) is not refused: its unit asks the name again."""
    for task in durable_spec["source"]["tasks"]:
        route = task.get("parent_route") or {}
        if is_unrouted_base_url(route.get("base_url")):
            return _no_address(route.get("provider"))
    return None


def start_fallback_reason(child):
    """Why the child was built on a fallback, not its own route: its credentials did not resolve at spawn, or its
    constructor left the route. The fallback is then its home route (each turn's restore reinstalls it and clears
    ``_fallback_activated``), so only this says another model answers. ``""`` when it started on its own route."""
    reasons = (getattr(child, name, None) for name in ("_spawn_fallback_reason", "_init_fallback_reason"))
    return next((reason for reason in reasons if isinstance(reason, str) and reason), "")


def persist_task_route(child, creds, routing_cfg, *, source):
    """``(parent_route, credential_ref)`` of one task: its route, and where a unit finds the key for it."""
    route = persist_route(child)
    # Only the switch made before the build is in this route. One the constructor made is not: the unit builds the
    # child's own route again, and its constructor says so if it has to leave it too.
    if reason := getattr(child, "_spawn_fallback_reason", None):
        route["fallback_reason"] = reason
    if source != "live-parent":
        if routing_cfg.get("base_url"):
            return route, {"source": "delegation_config"}
        if creds.get("endpoint_by_name"):
            # The name owns this endpoint, so the unit asks the name again. A recorded copy is what THIS
            # process resolved: nine units died comparing one that had gone stale (t_7a9d56bf).
            route.update(base_url=None, api_mode=None)
    return route, {"source": "provider", "provider": route["provider"]}


def shown_endpoint(url, missing="(no endpoint)"):
    """Scheme, host and path only: the error is stored, and any query value may be a credential."""
    if not url:
        return missing
    return redact_url(url).split("?", 1)[0] if "://" in str(url) else "(not a URL)"


def _endpoint_mismatch(route, current, source):
    was, now = shown_endpoint(route.get("base_url")), shown_endpoint(current, "(unset)")
    return ValueError(
        "boomerang routing-unavailable: selected endpoint credentials could not be resolved: "
        f"the unit was dispatched on {was}, but {source} is now {now}"
        + (" with another query string or credentials" if was == now else ""))


def recover_route_parent(parent, route, *, credential_ref=None, delegation_cfg=None):
    from agent.route_snapshot import snapshot_parent
    from gateway.run import _resolve_runtime_agent_kwargs_for_provider

    if (not isinstance(route, dict)
            or not isinstance(route.get("provider"), str) or not route["provider"].strip()
            or not isinstance(route.get("model"), str) or not route["model"].strip()):
        raise ValueError("boomerang routing-unavailable: incomplete persisted identity")
    _validate_policy(route)
    if (credential_ref or {}).get("source") == "delegation_config":
        from agent.subagents.config import _resolve_delegation_credentials
        cfg = delegation_cfg or {}
        endpoint = cfg.get("base_url")
        if (not isinstance(endpoint, str) or not route.get("base_url")
                or endpoint.rstrip("/") != route["base_url"].rstrip("/")):
            raise _endpoint_mismatch(route, endpoint, "delegation.base_url")
        runtime = with_auth_lock_retry(
            lambda: _resolve_delegation_credentials({**cfg, "model": route["model"]}, parent), parent=parent)
        # The current config owns this key only for its configured endpoint. Do not
        # borrow an arbitrary provider key, even when that provider has the same URL.
    else:
        runtime = with_auth_lock_retry(
            lambda: _resolve_runtime_agent_kwargs_for_provider(route["provider"], target_model=route["model"]),
            parent=parent)
    if not runtime.get("api_key") or not runtime.get("base_url"):
        raise ValueError("boomerang routing-unavailable: credentials could not be resolved")
    if route.get("base_url") and route["base_url"].rstrip("/") != runtime["base_url"].rstrip("/"):
        raise _endpoint_mismatch(route, runtime["base_url"], f"the endpoint of provider {route['provider']!r}")
    if is_unrouted_base_url(runtime["base_url"]) and not route.get("fallback_chain"):
        # Nothing listens there, so the unit would only retry a refused connection. A fallback can still serve it.
        raise ValueError(f"boomerang routing-unavailable: {_no_address(route['provider'])}")
    view = snapshot_parent(parent)
    view.model = route["model"]
    view.provider = runtime["provider"]
    view.requested_provider = route["provider"]
    view.base_url = route.get("base_url") or runtime["base_url"]
    view.api_mode = route.get("api_mode") or runtime.get("api_mode")
    view.api_key = runtime["api_key"]
    view._client_kwargs = {"api_key": view.api_key, "base_url": view.base_url}
    view._fallback_chain = copy.deepcopy(route.get("fallback_chain") or [])
    view.request_overrides = copy.deepcopy(route.get("request_overrides") or {})
    for name, value in (route.get("routing_filters") or {}).items():
        setattr(view, name, copy.deepcopy(value))
    view._recorded_fallback_reason = str(route.get("fallback_reason") or "")
    return view


def recovered_task_parent(parent, task, record, *, inherits, delegation_cfg, transcript=None):
    """``(route_parent, inherits_route)`` of one task of a recorded unit: the parent its child is built from."""
    execution, route = record.get("execution") or {}, task.get("parent_route")
    if inherits and "parent_route" not in task and not isinstance(execution.get("fallback_chain"), list):
        raise ValueError("boomerang routing-unavailable: legacy record has unresolved parent fallback policy")

    def rebuild():
        if route is None:
            return parent
        ref = task.get("credential_ref")
        if ref is None and task.get("route_source") != "live-parent":
            ref = execution.get("credential_ref")
        return recover_route_parent(parent, route, credential_ref=ref, delegation_cfg=delegation_cfg)

    chosen = recovered_fork_parent(parent, task, record, transcript, rebuild)
    return chosen, inherits or route is not None or chosen is not parent


def record_refusals(tasks, refused):
    """Keep each dispatch refusal on its recorded task: no child was built for it, and its caller was told so."""
    for entry in refused:
        tasks[entry["task_index"]][DISPATCH_REFUSAL] = entry["error"]


def keep_refusals(tasks, routes):
    """*routes* of a recorded unit, where a task refused at its dispatch stays refused with the same line."""
    return [replace(route, error=task[DISPATCH_REFUSAL]) if task.get(DISPATCH_REFUSAL) else route
            for task, route in zip(tasks, routes)]
