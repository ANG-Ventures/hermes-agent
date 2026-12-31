"""Which lane a child runs on when its parent is pinned to one seat: a background review whose seat is reserved
for Fable (t_4db89772), and any child on another model than the pin's (:func:`lane_for_child`, t_afe3da49).

A one-seat lane (``claude-alx-27``) can be held for Fable: its relay lists Opus but answers it 503
``fable_reserved``. ``auxiliary.background_review.model_by_main: {fable: opus}`` keeps the session's own
provider, so every review of a Fable session on such a seat failed.
"""
from __future__ import annotations

import logging
from contextlib import suppress
from typing import Any, Optional

from agent.i18n import t

logger = logging.getLogger(__name__)


class ReviewSeatReserved(RuntimeError):
    """The review's seat is reserved for Fable and the config names no other usable lane for its model."""


def session_lane(agent: Any) -> str:
    """The lane the session runs on. A ``providers:`` entry resolves to ``provider="custom"``; its name is then
    only in ``requested_provider``."""
    from hermes_cli.fallback_config import effective_runtime_provider

    return effective_runtime_provider(None, {"provider": agent.provider,
                                             "requested_provider": getattr(agent, "requested_provider", None)})


def _alias_row(model: str) -> Any:
    """The ``model.aliases`` row that names a lane for ``model``: its own key first, then the slot that points at it."""
    from gateway.kanban_wake_child_route import _slot_alias
    from hermes_cli.model_registry import slot_canonicalise

    for key in dict.fromkeys((model.lower(), str(slot_canonicalise(model)[0]).lower())):
        alias = _slot_alias(key)
        # As for a wake: an alias with its own endpoint names no lane.
        if alias is not None and not alias.base_url and alias.provider not in ("", "auto", "custom"):
            return alias
    return None


def lane_for_child(lane: str, parent_model: Any, model: str) -> str:
    """The lane a child on ``model`` takes from a parent on ``lane``/``parent_model``: the parent's, unless that lane
    is one seat and the child's model is another one. A chat's seat pin is for the chat's model, and the seat may
    refuse any other (owner ruling 2026-12-19). Such a child runs where an unpinned call of its model does: the lane
    ``model.aliases`` names for it, else the seat's family pool. With neither, nothing else is known to serve it
    and the parent's lane stays. An unknown parent model counts as another one."""
    from hermes_cli.model_policy import is_sub_pin_route, sub_pin_family_pool
    from hermes_cli.model_registry import slot_resolve

    def model_id(name: Any) -> str:
        return str(slot_resolve(str(name or ""))[0] or "").lower()

    seat = lane.strip().lower().removeprefix("custom:")   # the same ``providers:`` entry under its other name
    if not is_sub_pin_route(None, seat) or model_id(parent_model) == model_id(model):
        return lane
    alias = _alias_row(model)
    return (alias.provider if alias is not None else sub_pin_family_pool(seat)) or lane


def _endpoint(base_url: Any, api_mode: Any) -> str:
    """What a client of this wire appends its path to; "" without a URL. Only the Messages client adds ``/v1``
    itself, so its URL may come without; on the other wires ``/seat`` and ``/seat/v1`` are two endpoints."""
    from agent.model_metadata import _localhost_to_ipv4
    from hermes_cli.route_identity import normalize_route_base_url

    url = _localhost_to_ipv4(normalize_route_base_url(str(base_url or "").split("?", 1)[0])).rstrip("/")
    return url.removesuffix("/v1") + "/v1" if url and api_mode == "anthropic_messages" else url


def _lane_endpoint(lane: str, model: str) -> str:
    """The lane's own :func:`_endpoint`; "" when it has none."""
    from hermes_cli.runtime_provider import resolve_runtime_provider

    # A lane with no usable key is refused, but still has an address: any key gets it, and this one is never sent.
    for key in (None, "address-only"):
        with suppress(RuntimeError, ValueError):
            own = resolve_runtime_provider(requested=lane, explicit_api_key=key, target_model=model)
            return _endpoint(own.get("base_url"), own.get("api_mode"))
    return ""


def on_another_endpoint(agent: Any, lane: str) -> bool:
    """Whether the session runs on another endpoint than its lane's own: the lane's name then pins no seat."""
    live, own = _endpoint(agent.base_url, agent.api_mode), _lane_endpoint(lane, agent.model)
    return bool(live and own) and live != own  # no endpoint to compare with: take the name at its word


def wake_lane(session: Any) -> str:
    """The lane a wake override is read against: :func:`session_lane`, but the bare ``custom`` of a chat whose
    ``providers:`` name is only a label on another endpoint."""
    provider = str(getattr(session, "provider", None) or "")
    lane = session_lane(session) if provider else ""
    return provider if lane != provider and on_another_endpoint(session, lane) else lane


def _seat_reserved(provider: str, model: str) -> bool:
    """:func:`seat_fable_reserved` of a lane under either of its names: ``custom:<lane>`` is the same entry."""
    from hermes_cli.kanban_provider_health import seat_fable_reserved

    lane = provider.strip().lower().removeprefix("custom:")
    # Every seat lane is a ``claude-`` name; asking about another one warns in a home without a lane table.
    return lane.startswith("claude-") and seat_fable_reserved(lane, model)


def lane_off_reserved_seat(agent: Any, model: str) -> Optional[tuple[str, str, Optional[str]]]:
    """None when the session's own lane may be asked for ``model``; else the ``(provider, model, api_key)`` that
    ``model.aliases`` names for it, the key None unless the alias has its own. Raises :class:`ReviewSeatReserved`
    when there is no such alias, or it cannot be used."""
    from hermes_cli.model_switch import direct_alias_api_key

    provider = session_lane(agent)
    if not _seat_reserved(provider, model) or on_another_endpoint(agent, provider):
        return None
    alias = _alias_row(model)
    if alias is None or _seat_reserved(alias.provider, alias.model):
        raise ReviewSeatReserved(f"{provider} is reserved for Fable and model.aliases names no other lane for {model}")
    key = direct_alias_api_key(alias) or None
    if alias.key_blank or (alias.key_env and not key):  # no other key stands in for the one the alias names
        raise ReviewSeatReserved(f"{provider} is reserved for Fable and the key of the {model} alias is empty")
    logger.info("Background review: %s is reserved for Fable; %s runs on %s/%s", provider, model,
                alias.provider, alias.model)
    return alias.provider, alias.model, key


def report_skipped_review(agent: Any, error: ReviewSeatReserved, explicit: bool) -> None:
    """Log the skip. A ``/refine`` (``explicit``) has already said it started, so its refusal goes where its summary
    would: a side agent built for one ``/refine`` has that callback and no other way into the chat."""
    logger.warning("Background review skipped: %s", error)
    if not explicit:
        return
    label = t("display.review.aux_failure_label")
    if agent.background_review_callback:
        with suppress(Exception):
            agent.background_review_callback(f"⚠ Auxiliary {label} failed: {error}")
    else:
        agent._emit_auxiliary_failure(label, error)
