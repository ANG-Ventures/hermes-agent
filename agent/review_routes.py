"""Which route a background review runs on, and which it moves to when that one has no capacity (t_f716465b).

``auxiliary.background_review.model_by_main`` maps part of the main model's name to one review model on the
session's own provider, or to a list of routes tried in order. The list's first usable item is the review's runtime.
The rest become the fork's fallback chain, so what moves a review on is the classifier and the walk every agent's
``fallback_providers`` use. 2027-01-02: Opus on Claude Duet answered 503 ``NO_SEAT_FOR_MODEL`` 259 times in 6 h, and
a review had nowhere else to go.
"""
from __future__ import annotations

import logging
from contextlib import suppress
from typing import Any, Optional, Union

from agent.fable_seat_route import ReviewSeatReserved, lane_off_reserved_seat, session_lane
from agent.i18n import t

logger = logging.getLogger(__name__)


def review_model_by_main(agent: Any, task: dict[str, Any]) -> Optional[Union[str, list[str]]]:
    """What ``auxiliary.background_review.model_by_main`` names for this session's main model (a model, or a list of
    routes), or None when no key matches. Keys are case-insensitive parts of the main model's name and the longest
    match wins, so ``fable-t`` beats ``fable`` whatever the YAML order."""
    by_main, main = task.get("model_by_main"), str(agent.model or "").lower()
    if not isinstance(by_main, dict):
        return None
    hits = [(str(k).strip().lower(), _names(v)) for k, v in by_main.items()]
    hits = [(k, v) for k, v in hits if k and v and k in main]
    return max(hits, key=lambda hit: len(hit[0]))[1] if hits else None


def _names(value: Any) -> Union[str, list[str]]:
    if isinstance(value, list):
        return [name for item in value if (name := str(item or "").strip())]
    return str(value or "").strip()


def _same_provider_runtime(agent: Any, parent: dict[str, Any], model: str) -> dict[str, Any]:
    """``parent`` (the session's live endpoint, credentials and pool) running ``model`` instead. Never re-resolved
    by provider name: that would lose a per-session endpoint or key. ``max_tokens`` and the request overrides
    (extra_body, fast tier) were chosen for the main model; AIAgent re-adds the config's extra_body for ``model``."""
    from hermes_cli.model_switch import model_derived_api_mode
    from hermes_cli.models import normalize_opencode_base_url
    requested = getattr(agent, "requested_provider", None) or agent.provider
    rt = {**parent, "model": model, "requested_provider": requested, "max_tokens": None, "request_overrides": {},
          "routed": True}
    # Some providers (OpenCode, Nous) choose the wire format, and with it the URL, per model.
    if (api_mode := model_derived_api_mode(requested, model, parent["api_key"] or "")) is not None:
        rt["api_mode"] = "codex_responses" if api_mode == "codex_app_server" else api_mode
        rt["base_url"] = normalize_opencode_base_url(requested, api_mode, parent["base_url"]) or None
    return rt


def lane_runtime(entry: dict[str, Any], *, for_session: bool = False) -> dict[str, Any]:
    """The runtime of a route on a provider of its own (``provider``, ``model``, optional ``base_url``/``api_key``).
    ``for_session``: the route stands in for the session's provider, so the fork also takes the lane's own name and
    the session's OpenRouter restrictions. Raises when the provider cannot be used."""
    from hermes_cli.fallback_config import fallback_entry_runtime_kwargs
    from hermes_cli.runtime_provider import resolve_runtime_provider
    rp = resolve_runtime_provider(**fallback_entry_runtime_kwargs(entry, "auxiliary.background_review"))
    return {
        "provider": rp.get("provider") or entry["provider"], "model": rp.get("model") or entry["model"],
        **{key: rp.get(key) for key in ("api_key", "base_url", "api_mode", "credential_pool", "command")},
        "request_overrides": dict(rp.get("request_overrides") or {}),
        "args": list(rp.get("args") or []), "routed": True,
        **({"requested_provider": rp.get("requested_provider") or entry["provider"]} if for_session else {}),
    }


def session_model_runtime(agent: Any, parent: dict[str, Any], model: str) -> dict[str, Any]:
    """``model`` on the session's own provider, or on the lane ``model.aliases`` names for it when the session's seat
    is reserved for Fable. Raises :class:`ReviewSeatReserved` when that lane is missing or unusable: the main model
    would be the costly one the config moved the review off."""
    moved = lane_off_reserved_seat(agent, model)
    if moved is None:
        return parent if model == agent.model else _same_provider_runtime(agent, parent, model)
    provider, model, key = moved
    if (provider, model) == (agent.provider, agent.model) and not key:  # but for the alias's own key
        return parent
    try:
        return lane_runtime({"provider": provider, "model": model, "api_key": key}, for_session=True)
    except Exception as e:
        raise ReviewSeatReserved(f"the seat is reserved for Fable and {provider} is not usable: {e}") from e


def _lane_entry(agent: Any, item: str) -> Optional[dict[str, Any]]:
    """The ``fallback_providers``-shaped entry of a list item that names its own lane: an alias (``opus-a``) or
    ``provider/model``. None for a model on the session's provider. An alias that only says where a model of its own
    name usually runs (``opus: claude-alr/opus``) is that model: a plain ``opus`` stays with the session."""
    from gateway.kanban_wake_child_route import _slot_alias
    from hermes_cli.config import load_config_readonly
    from hermes_cli.model_switch import direct_alias_runtime_request
    from hermes_cli.providers import is_aggregator

    alias = _slot_alias(item.lower())
    if alias is not None and alias.model.lower() != item.lower():
        provider, key = direct_alias_runtime_request(alias)
        if alias.key_blank or (alias.key_env and not key):  # no other key stands in for the one the alias names
            raise ValueError(f"the key of the {item} alias is empty")
        entry = {"provider": provider, "model": alias.model, "base_url": alias.base_url, "api_key": key}
        return {k: v for k, v in entry.items() if v}
    provider, slash, model = (part.strip() for part in item.partition("/"))
    if not slash:
        return None
    # An aggregator's own ids look the same (``anthropic/claude-opus-4.6``); only a configured provider leaves it.
    if is_aggregator(session_lane(agent)) and provider.lower() not in (load_config_readonly().get("providers") or {}):
        return None
    return {"provider": provider, "model": model}


def _item_route(agent: Any, parent: dict[str, Any], item: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(runtime, fallback entry)`` of one list item. Raises when it cannot be used."""
    entry = _lane_entry(agent, item)
    if entry is not None:
        if (entry["provider"], entry["model"]) == (agent.provider, agent.model) and len(entry) == 2:
            return parent, entry
        return lane_runtime(entry, for_session=True), entry
    runtime = session_model_runtime(agent, parent, item)
    lane = runtime.get("requested_provider") or session_lane(agent)
    live = {key: runtime.get(key) for key in ("base_url", "api_key", "api_mode")}
    # The session may run on an endpoint or key of its own; a key that is not a plain string is the provider's to mint.
    own = {k: v for k, v in live.items() if v} if isinstance(live["api_key"], str) and live["api_key"] else {}
    return runtime, {"provider": lane, "model": runtime["model"], **own}


def resolve_route_list(agent: Any, parent: dict[str, Any], items: list[str]) -> dict[str, Any]:
    """The runtime of the first usable item, with the later ones as its ``fallback_model`` chain. An item that cannot
    be resolved is left out with the routing warning. With none usable the review runs on the main model, except when
    a seat reserved for Fable is the reason: then it is skipped, as for a single model."""
    usable: list[tuple[dict[str, Any], dict[str, Any]]] = []
    failed: list[tuple[str, Exception]] = []
    for item in items:
        try:
            usable.append(_item_route(agent, parent, item))
        except Exception as e:  # health: allow BLE001 -- any unusable item is reported below and left out
            failed.append((item, e))
    if not usable and (reserved := next((e for _item, e in failed if isinstance(e, ReviewSeatReserved)), None)):
        raise reserved
    start = usable[0][0] if usable else parent
    for item, error in failed:
        provider, slash, model = item.partition("/")
        warn_routing_fallback(agent, provider if slash else session_lane(agent), model or item, error, start)
    return {**start, "fallback_model": [entry for _runtime, entry in usable[1:]]}


def warn_routing_fallback(agent: Any, task_provider: str, task_model: str, error: Exception,
                          used: dict[str, Any]) -> None:
    """A configured review route could not be resolved, so the fork runs on ``used`` (the main model, or another
    item of the list). That was a debug-level line nobody saw (#116055): the misrouted model never ran and nothing
    said so. User-visible notice once per agent (same rail as the reasoning_effort notice); log every time."""
    error_line = str(error).splitlines()[0] if str(error) else ""
    provider, model = used.get("requested_provider") or used["provider"], used["model"]
    logger.warning(
        "auxiliary.background_review.provider=%r (model %r) could not be resolved: %s — background reviews "
        "run on %s%s/%s instead.", task_provider, task_model, error_line,
        "" if used.get("routed") else "the main model ", provider, model)
    message = t("display.review.routing_fallback_warning", task_provider=task_provider, task_model=task_model,
                error=error_line, provider=provider, model=model)
    if getattr(agent, "_warned_bg_review_routing", False):
        return
    agent._warned_bg_review_routing = True
    emit = getattr(agent, "_emit_warning", None)
    if callable(emit):
        with suppress(Exception):
            emit(message)
