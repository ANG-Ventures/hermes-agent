"""Per-request ``model_options`` decoding and agent runtime resolution, lifted from ``platforms/api_server.py``.

Keeps the api_server facade under its frozen line cap (root AGENTS.md god-file
guidance: move code into a topical sibling). ``api_server.py`` re-exports
``_request_service_tier`` and ``_request_reasoning_config`` so existing importers
are unaffected; the helpers those two read stay in the facade and are imported
lazily (call time) to avoid an import cycle.
"""

from typing import Any, Dict, Optional


def _request_reasoning_config(model_options: Any) -> Optional[dict[str, Any]]:
    """Translate model_options (structured ``reasoning`` or legacy ``reasoning_effort``) into
    AIAgent reasoning_config; unknown effort values are ignored, never raised."""
    if not isinstance(model_options, dict):
        return None
    reasoning = model_options.get("reasoning")
    enabled: Any = None
    effort: Any = None
    if isinstance(reasoning, dict):
        enabled = reasoning.get("enabled")
        effort = reasoning.get("effort")
    effort = model_options.get("reasoning_effort", effort)
    effort_norm = str(effort).strip().lower() if effort is not None else ""
    if enabled is False or effort_norm == "none":
        return {"enabled": False}
    from gateway.platforms.api_server import _REASONING_EFFORTS

    if effort_norm in _REASONING_EFFORTS and effort_norm != "none":
        return {"enabled": True, "effort": effort_norm}
    if enabled is True:
        return {"enabled": True}
    return None


def _request_service_tier(model_options: Any) -> Any:
    """Return a per-request service_tier override or _REQUEST_OPTION_MISSING."""
    from gateway.platforms.api_server import _REQUEST_OPTION_MISSING, _clean_request_string, _coerce_request_bool

    if not isinstance(model_options, dict):
        return _REQUEST_OPTION_MISSING
    if "service_tier" in model_options:
        raw_tier = model_options.get("service_tier")
        return _clean_request_string(raw_tier) if isinstance(raw_tier, str) else raw_tier
    if "fast" in model_options:
        return "priority" if _coerce_request_bool(model_options.get("fast"), default=False) else None
    return _REQUEST_OPTION_MISSING


def _request_agent_overrides(
    body: Any, *, virtual_model: Optional[str] = None, allow_bare_model: bool = True
) -> dict[str, Any]:
    """Extract per-request model/provider/options for _run_agent.

    The virtual model (``hermes-agent``) means "gateway default". A bare ``model`` without
    ``provider`` is honored only when ``allow_bare_model`` (generic clients hardcode "gpt-4o";
    OpenAI-compatible handlers pass the ``direct_model_requests`` opt-in, Hermes-native
    endpoints always allow it). An explicit ``provider`` is always honored.
    """
    from gateway.platforms.api_server import _clean_request_string

    if not isinstance(body, dict):
        return {}
    overrides: dict[str, Any] = {}
    provider = _clean_request_string(body.get("provider"))
    if provider:
        overrides["requested_provider"] = provider
    model = _clean_request_string(body.get("model"))
    if model and model != virtual_model and (provider or allow_bare_model):
        overrides["requested_model"] = model
    model_options = body.get("model_options")
    if isinstance(model_options, dict):
        overrides["model_options"] = dict(model_options)
    return overrides


def _foreign_chat_refusal(runner: Any, session_key: str) -> str:
    """Why this request may not use the chat *session_key* names, "" when it may: under multiplexing the key's
    profile must be the request's own, which both the direct and the durable path bind as the active home. A key
    that names no profile, and a gateway that serves one, are not judged."""
    if not getattr(getattr(runner, "config", None), "multiplex_profiles", False):
        return ""
    from gateway.session_authorities import served_profile_name
    from hermes_constants import get_hermes_home
    from session_keys import profile_from_session_key
    owner, own = profile_from_session_key(session_key), served_profile_name(get_hermes_home())
    if owner is None or owner == own:
        return ""
    return (f"The session key names a chat of profile `{owner}`, but this request is for profile `{own}`. "
            f"No provider request was made; send it to profile `{owner}`, or use a key of `{own}`.")


def chat_model_override(session_key: str) -> Optional[dict[str, Any]]:
    """The route of the ``/model`` choice of the chat *session_key* names. None only without one (or after a
    clear): a choice that cannot be read or run raises the provider error, as it stops the chat's own turn. So
    does a key of another profile, before any of its state is read: one runner holds every served profile's chats."""
    from gateway.channel_pin import ignores_pick
    from gateway.platforms.api_server import _ProviderAuthResolutionError
    from gateway.run import SessionRouteUnavailableError, _credential_pool_for_provider, _gateway_runner_ref
    from gateway.run_turn_prepare import resolve_chat_model_route
    runner = _gateway_runner_ref()
    if runner is None:
        return None
    if refusal := _foreign_chat_refusal(runner, session_key):
        raise _ProviderAuthResolutionError(refusal) from SessionRouteUnavailableError(refusal)
    entry = runner.session_store.entry_for(session_key)
    if entry is not None and ignores_pick(runner, entry.origin, session_key):
        return None  # a pinned channel's own turns never run the pick either
    try:
        override = resolve_chat_model_route(runner, session_key)
    except SessionRouteUnavailableError as exc:
        raise _ProviderAuthResolutionError(str(exc)) from exc
    if override and override.get("api_key") and override.get("credential_pool") is None:
        override = {**override, "credential_pool": _credential_pool_for_provider(
            override.get("provider"), override.get("model"), override.get("base_url"))}
    return override


def resolve_agent_runtime(
    adapter: Any, *, session_id: Optional[str], gateway_session_key: Optional[str], requested_model: Optional[str],
    requested_provider: Optional[str], route: Optional[dict[str, Any]], session_model: Optional[str] = None,
    confirmed_runtime_lock: bool = False,
) -> tuple:
    """The ``(model, runtime_kwargs, session_override, request_model, request_provider,
    primary_auth_failure, resolved_route)`` an agent for this request runs with; shared by
    ``_create_agent`` and admission checks that must judge the same runtime (e.g. audio input)."""
    from gateway.platforms.api_server import _ProviderAuthResolutionError, _clean_request_string
    from gateway.run import _resolve_runtime_agent_kwargs, _resolve_gateway_model
    from agent.primary_auth_fallback import RUNTIME_KEY, route_snapshot
    # Choose the credential source before resolving auth: an unrelated default may be unavailable.
    session_override = (None if confirmed_runtime_lock else
                        adapter._session_model_override_for(gateway_session_key or session_id))
    route_cfg = route if isinstance(route, dict) else {}
    selected_provider = (
        _clean_request_string(session_override.get("provider")) if session_override else
        None if session_model and not confirmed_runtime_lock else
        _clean_request_string(requested_provider) or _clean_request_string(route_cfg.get("provider")))
    # RuntimeError is caught ONLY here (sole provider-auth raiser); the typed subclass keeps run_conversation() errors distinct.
    try:
        if selected_provider:
            from hermes_cli.runtime_provider import _get_model_config
            runtime_kwargs = {"provider": _get_model_config().get("provider")}
        else:
            runtime_kwargs = _resolve_runtime_agent_kwargs()
    except RuntimeError as exc:
        raise _ProviderAuthResolutionError(str(exc)) from exc
    # A fallback runtime's own ``model`` overrides config and must not collide with the spread.
    model = runtime_kwargs.pop("model", None) or _resolve_gateway_model()
    runtime_kwargs.pop("_fallback_notice", None)  # raw API surface: the switch is already logged
    primary_auth_failure, resolved_route = runtime_kwargs.pop(RUNTIME_KEY, None), route_snapshot(runtime_kwargs)
    model, session_override, request_model, request_provider = adapter._select_agent_runtime(
        runtime_kwargs, model,
        requested_model=requested_model, requested_provider=requested_provider, route=route,
        session_model=session_model, confirmed_runtime_lock=confirmed_runtime_lock,
        gateway_session_key=gateway_session_key, session_id=session_id,
        require_selected_provider=bool(selected_provider))
    return model, runtime_kwargs, session_override, request_model, request_provider, primary_auth_failure, resolved_route
