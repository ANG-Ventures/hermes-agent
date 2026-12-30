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
    turn with no accepted call has only the live route to name (Prism 3931f89e7f03). A one-shot continuation
    names no effort (``sent_route``): the call before it does, most often the reply cut at the length limit
    that it continues, which is billed but not accepted (Prism 4f25acc823a6). With no accepted call, the
    effort is still one that was sent on the live route, when a call was: its row has the wire form of the
    model, and ``live_model`` where that differs (Prism 38ef9125bff9)."""
    calls = list(turn_calls)
    while calls and not calls[-1].get("route"):
        calls.pop()
    if calls:
        route = calls[-1]["route"]
    else:
        route = live_route(agent)
        calls = [call for call in turn_calls if route["model"] in (call.get("model"), call.get("live_model"))
                 and all(call.get(key) == route[key] for key in ("provider", "base_url"))]
    efforts = ((call.get("route") or call).get("reasoning_effort") for call in reversed(calls))
    effort = next((sent for sent in efforts if sent is not None), None)
    return {**route, **({} if effort is None else {"reasoning_effort": effort})}


def live_reasoning_effort(agent: Any) -> Optional[str]:
    """Resolved reasoning-effort label of the agent's CURRENT route; None when unknown.

    The same value the runtime footer prints: ``reasoning_label``
    over the LIVE ``agent.reasoning_config`` (session ``/reasoning`` override,
    per-model override and fallback-entry effort already folded in), never the
    config default re-read from disk. ``none`` when reasoning is disabled.

    Two cases do not trust that config:

    - reasoning recovery rewrote the request for the session
      (``_reasoning_disable_rejected``: the route refused the OFF and the floor
      effort was sent; ``_reasoning_effort_rejected``: the route refused the
      level and the fields were omitted). The requested config is then not
      what ran: record what went on the wire (``_wire_reasoning_config``) --
      the floor, or None (unknown) when the effort was omitted and the route
      applied its own default.
    - the agent carries no config at all (unset ``agent.reasoning_effort``):
      the provider default ``unset_reasoning_default`` resolves is the truth,
      re-derived here rather than read from ``_wire_reasoning_config``: the
      one-shot ``_ephemeral_reasoning_off`` continuation rewrites the last
      request's wire config to a disable for a single follow-up call, which
      is not the effort the turn ran at.
    """
    from hermes_constants import reasoning_label

    recovered = bool(
        getattr(agent, "_reasoning_disable_rejected", False)
        or getattr(agent, "_reasoning_effort_rejected", False)
    )
    if recovered:
        return reasoning_label(getattr(agent, "_wire_reasoning_config", None)) or None
    cfg = getattr(agent, "reasoning_config", None)
    if cfg is None:
        from agent.reasoning_params import unset_reasoning_default
        cfg = unset_reasoning_default(agent)
    label = reasoning_label(cfg) or None
    if (isinstance(cfg, dict) and cfg.get("enabled") is False
            and getattr(agent, "api_mode", None) == "anthropic_messages"):
        # Opus/Sonnet 5.6 refuse a disable; the adapter sends off as adaptive at
        # ``low``. Record that, the saved preference stays ``none`` (t_87a1d18a).
        from agent.anthropic_adapter import off_reasoning_wire_effort
        label = off_reasoning_wire_effort(str(getattr(agent, "model", "") or "")) or label
    return label


def request_reasoning_effort(request: Any) -> str:
    """The effort ``request`` itself asks for: a known level, ``none`` for an explicit off, "" when it names
    neither (a thinking budget, a provider's own field). ``extra_body`` is merged over the body, as the SDK does;
    Bedrock Converse carries the model's own fields in ``additionalModelRequestFields``."""
    from hermes_constants import VALID_REASONING_EFFORTS, reasoning_label

    if not isinstance(request, dict):
        return ""
    body = dict(request)
    for nested in ("extra_body", "additionalModelRequestFields"):
        if isinstance(fields := request.get(nested), dict):
            body.update(fields)
    thinking, output, nova = body.get("thinking"), body.get("output_config"), body.get("reasoningConfig")
    if any(isinstance(switch, dict) and switch.get("type") == "disabled" for switch in (thinking, nova)):
        return "none"
    for asked in (body.get("reasoning_effort"), reasoning_label(body.get("reasoning")),
                  output.get("effort") if isinstance(output, dict) else None,
                  nova.get("maxReasoningEffort") if isinstance(nova, dict) else None):
        label = asked.strip().lower() if isinstance(asked, str) else ""
        if label == "none" or label in VALID_REASONING_EFFORTS:
            return label
    return ""


def built_request(agent: Any, request: Any) -> tuple[Any, Any, Optional[str]]:
    """What the agent itself put in ``request``, before any middleware: (live model, request model, one-shot
    effort). The last is the effort the continuation that turns thinking off for one call went out with
    (``low`` where the model takes no off, "" where the request names none), None on every other request, and on
    a route that refused an off or a level, where the continuation goes out as an ordinary call."""
    refused = getattr(agent, "_reasoning_disable_rejected", False) or getattr(agent, "_reasoning_effort_rejected", False)
    one_shot = None
    if getattr(agent, "_wire_one_shot_off", False) is True and not refused:
        one_shot = request_reasoning_effort(request)
    return agent.model, request.get("model") if isinstance(request, dict) else None, one_shot


def sent_route(agent: Any, request: Any, built: tuple[Any, Any, Optional[str]]) -> dict[str, str]:
    """The live route with the model and the effort ``request`` carries, else the live effort: middleware can
    change either without the other (Prism af81170661e2). ``built`` is ``built_request``: the wire form of the
    live model keeps the slot and names that model as ``live_model``; a model middleware put in has neither. A
    one-shot off still as the agent built it leaves ``reasoning_effort`` out, for ``turn_route`` to take from
    the call before."""
    route = live_route(agent)
    sent = request.get("model") if isinstance(request, dict) else None
    if isinstance(sent, str) and sent:
        if sent != route["model"]:
            if (route["model"], sent) == built[:2]:
                route["live_model"] = route["model"]
            else:
                route["model_slot"] = ""
        route["model"] = sent
    try:
        effort = request_reasoning_effort(request)
        if effort != built[2]:
            route["reasoning_effort"] = effort or live_reasoning_effort(agent) or ""
    except Exception:  # health: allow BLE001 -- a label for the ledger never stops a request
        logger.debug("reasoning effort of the dispatched route not read", exc_info=True)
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
