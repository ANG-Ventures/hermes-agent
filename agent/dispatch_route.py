"""The route a main-lane request is dispatched on, and the provider name its usage is billed and recorded under."""

from __future__ import annotations

import logging
from typing import Any, Optional

from agent import usage_pricing
from agent.model_slots import served_slot

logger = logging.getLogger(__name__)


def billing_provider_with_requested(provider: Optional[str], requested_provider: Optional[str]) -> Optional[str]:
    """A ``providers.gemini-bridge`` config dispatches as runtime provider ``custom`` and keeps the
    name only as ``requested_provider`` (``gemini-bridge``, or ``custom:gemini-bridge`` as model setup
    saves it); price that route as ``gemini-bridge``. Only those exact
    requested names on a ``custom`` dispatch, never base_url, so other custom endpoints are untouched."""
    if (provider or "").strip().lower() == "custom" and (requested_provider or "").strip().lower() in ("gemini-bridge", "custom:gemini-bridge"):
        return "gemini-bridge"
    return provider


def _named_entry(agent: Any) -> str:
    """The named custom entry the live route runs on (``dispatched_entry_key``), else "". Looked up once
    per route, so a config edit mid-session cannot rename a route already in use. Never raises: a route
    whose entry cannot be read is billed as bare ``custom``, and asked again at the next dispatch.

    A delegated child's provider is already its entry's key (``cpa``, or ``custom:cpa``). It is billed as
    ``custom`` when that is a subscription lane's name on a foreign host, as at dispatch: the stored name
    carries no URL, so a reprice would find the lane in it. A provider plugin of that name keeps it, unless
    an entry with the plugin's key owns this address and the plugin is elsewhere (Prism 561207f2e01f)."""
    route = tuple(str(getattr(agent, attr, "") or "") for attr in ("provider", "requested_provider", "base_url", "api_mode"))
    if usage_pricing.lane_name_on_foreign_host(route[0], route[2]) and usage_pricing._is_named_endpoint(route[0]):
        return "custom"
    known = getattr(agent, "_named_entry_routes", None)
    if not isinstance(known, dict):
        known = agent._named_entry_routes = {}
    if route in known:
        return known[route]
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.runtime_provider_custom import dispatched_entry_key, entry_shadows_plugin
    try:
        if route[0] == "custom":
            name = dispatched_entry_key(*route[1:]) or ""
        else:
            name = "custom" if entry_shadows_plugin(route[0], route[2]) else ""
    except (Exception, ConfigBackendUnavailable):  # health: allow BLE001 -- the outage is a SystemExit; billing never ends a turn
        logger.debug("named custom entry lookup failed; billing the route as custom", exc_info=True)
        return ""
    known[route] = name
    return name


def recorded_provider(agent: Any, route: Optional[dict] = None) -> str:
    """The provider usage is recorded under for ``route`` (default: the live one): the named custom entry
    it runs on, else the dispatch provider."""
    route = live_route(agent) if route is None else route
    return route.get("billing_provider") or route["provider"]


def turn_route(agent: Any, turn_calls: list[dict[str, Any]]) -> dict[str, str]:
    """The route a turn is recorded under: the dispatch snapshot of its last accepted call, never the live
    route, which a later failed fallback (or a voice turn's end) has already put back on the primary. A
    turn with no accepted call has only the live route to name (Prism 3931f89e7f03)."""
    return next((call["route"] for call in reversed(turn_calls) if call.get("route")), None) or live_route(agent)


def sent_route(agent: Any, request: Any, built: tuple[Any, Any]) -> dict[str, str]:
    """The live route with the model ``request`` carries. ``built`` is (live model, request model) before any
    middleware: the wire form of the live model keeps the slot; a model middleware put in has none."""
    route = live_route(agent)
    sent = request.get("model") if isinstance(request, dict) else None
    if isinstance(sent, str) and sent:
        if sent != route["model"] and (route["model"], sent) != built:
            route["model_slot"] = ""
        route["model"] = sent
    return route


def live_route(agent: Any) -> dict[str, str]:
    """Snapshot of the agent's CURRENT route, safe to keep across a call. ``billing_provider`` is there
    only on a named custom entry; ``provider`` stays the dispatch provider."""
    return {
        **({"billing_provider": name} if (name := _named_entry(agent)) else {}),
        "provider": str(getattr(agent, "provider", "") or ""),
        "model": str(getattr(agent, "model", "") or ""),
        "base_url": str(getattr(agent, "base_url", "") or ""),
        "api_mode": str(getattr(agent, "api_mode", "") or ""),
        "model_slot": served_slot(agent),
    }
