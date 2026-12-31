"""Where a background review goes when its seat is reserved for Fable (t_4db89772).

A one-seat lane (``claude-alx-27``) can be held for Fable: its relay lists Opus but answers it 503
``fable_reserved``. ``auxiliary.background_review.model_by_main: {fable: opus}`` keeps the session's own
provider, so every review of a Fable session on such a seat failed.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)


class ReviewSeatReserved(RuntimeError):
    """The review's seat is reserved for Fable and the config names no other usable lane for its model."""


def _alias_row(model: str) -> Any:
    """The ``model.aliases`` row that names a lane for ``model`` (a slot, or the id one slot points at)."""
    from gateway.kanban_wake_child_route import _slot_alias
    from hermes_cli.model_registry import slot_canonicalise

    alias = _slot_alias(str(slot_canonicalise(model)[0]).lower())
    # As for a wake: an alias with its own endpoint names no lane.
    return None if alias is None or alias.base_url or alias.provider in ("", "auto", "custom") else alias


def lane_off_reserved_seat(provider: Optional[str], model: str) -> Optional[tuple[str, str]]:
    """None when ``provider`` may be asked for ``model``; else the ``(provider, model)`` that ``model.aliases``
    names for it. Raises :class:`ReviewSeatReserved` when there is none, or its seat is reserved too."""
    from hermes_cli.kanban_provider_health import seat_fable_reserved

    # Every seat lane is a ``claude-`` name; asking about another one warns in a home without a lane table.
    if not str(provider or "").lower().startswith("claude-") or not seat_fable_reserved(provider, model):
        return None
    alias = _alias_row(model)
    if alias is None or seat_fable_reserved(alias.provider, alias.model):
        raise ReviewSeatReserved(f"{provider} is reserved for Fable and model.aliases names no other lane for {model}")
    logger.info("Background review: %s is reserved for Fable; %s runs on %s/%s", provider, model,
                alias.provider, alias.model)
    return alias.provider, alias.model
