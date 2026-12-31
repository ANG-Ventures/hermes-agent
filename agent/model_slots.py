"""Slot names (``sol``, ``opus``, ``grok``, ...) resolved to real model ids for a live agent.

Spec: hermes-home ``plans/2026-11-19_model-slot-aliases-spec.md`` section 3.3 (D1 A). A seat
may be configured with a slot name; the runtime reads ``<root>/config/model-slots.json``
(:func:`hermes_cli.model_registry.slot_view`) and puts the resolved id in ``agent.model``, so
every lookup keyed on ``agent.model`` (context length, pricing, effort tables, compression
thresholds, cache keys) and the wire see the real id. The slot name is kept in
``agent._model_slot``; :func:`refresh_slot_for_turn` re-resolves it at each turn start, so a
re-rendered view moves the next turn to the new id with no restart and no pin migration.
"""
from __future__ import annotations

import logging
from typing import Any

from agent.notice_text import NoticeKind, NoticeText
from hermes_cli.model_registry import _split_prefixed, slot_resolve

logger = logging.getLogger(__name__)


def apply_slot_at_init(agent: Any) -> None:
    """Resolve ``agent.model`` once, before routing/context/compressor setup reads it."""
    resolved, slot = slot_resolve(getattr(agent, "model", None))
    agent._model_slot = slot
    if slot:
        logger.info("model slot %s -> %s", slot, resolved)
        agent.model = resolved


def refresh_slot_for_turn(agent: Any) -> bool:
    """Turn start: move a slot-configured agent to the slot's current id. True when it moved.

    Runs after the primary-runtime restore, so it only acts on the primary route (a turn still
    held on a fallback keeps it; the next restored turn picks the flip up). A view that went
    missing or dropped the slot keeps the id already in use rather than putting a bare slot name
    on the wire.
    """
    slot = getattr(agent, "_model_slot", None)
    if not slot or getattr(agent, "_fallback_activated", False):
        return False
    old_id = agent.model
    moved = _follow_slot(agent, slot)
    _announce_slot_move(agent, slot, old_id)
    return moved


def _announce_slot_move(agent: Any, slot: str, old_id: str) -> None:
    """One chat line the first time this session's slot runs another model than on its previous turn.

    The previous model is the persisted route baseline (``Known``), so a move that landed while the
    agent was rebuilt (cache eviction, gateway restart) is told too; without a baseline for this slot
    it is the id the live agent just left."""
    known = getattr(agent, "_route_known", None)
    previous = known.intended.model if known is not None and known.model_slot == slot else old_id
    move = (_split_prefixed(previous or "")[1], _split_prefixed(agent.model or "")[1])
    if move[0] == move[1]:
        agent._slot_move_announced = None
        return
    if getattr(agent, "_slot_move_announced", None) == move:
        return  # told already; the turn that told it failed before the baseline advanced
    agent._slot_move_announced = move
    agent._emit_status(NoticeText(
        f"🔄 Model update: {previous} → {agent.model}. This chat is set to \"{slot}\", and \"{slot}\" now "
        f"means {agent.model}. It stays on this model.", NoticeKind.ROUTE_CHANGE))


def _follow_slot(agent: Any, slot: str) -> bool:
    new_id, new_slot = slot_resolve(slot)
    # Bare-id compare: init may have normalized the lane prefix off agent.model.
    if not new_slot or not new_id or _split_prefixed(new_id)[1] == _split_prefixed(agent.model or "")[1]:
        return False
    old_id = agent.model
    try:
        from agent.agent_runtime_helpers import switch_model

        switch_model(
            agent, slot, agent.provider,
            api_key=getattr(agent, "api_key", "") or "",
            base_url=getattr(agent, "base_url", "") or "",
            api_mode=getattr(agent, "api_mode", "") or "",
            persist_billing_route=False, persist_fallback=False,
        )
    except Exception:
        logger.warning("model slot %s: switch %s -> %s failed; keeping %s",
                       slot, old_id, new_id, old_id, exc_info=True)
        return False
    logger.info("model slot %s moved: %s -> %s", slot, old_id, agent.model)
    return True


def adopt_slot(agent: Any, slot: str) -> None:
    """Record ``slot`` as the slot of an agent built from its already-resolved id (cron, t_a8fd1cfa).

    Routing is untouched: ``agent.model`` stays the id the caller resolved. The init snapshot gets
    the slot too, so a later primary restore keeps it. No-op when init already found a slot, and
    when init started on a fallback rung: then the rung serves and the init snapshot is the rung's
    route, so neither may carry the primary's slot (the row would pair it with the rung's id).
    """
    if not slot or getattr(agent, "_model_slot", None) or getattr(agent, "_fallback_activated", False):
        return
    agent._model_slot = slot
    rt = getattr(agent, "_primary_runtime", None)
    if isinstance(rt, dict):
        rt["model_slot"] = slot


def served_slot(agent: Any) -> str:
    """Slot of the seat that is serving now, for the turn row (``model_slot``; t_5c87d313).

    On a fallback rung it is the rung's slot (``''`` for a literal rung, or when the rung's slot
    was never recorded), never the primary's: ``agent._model_slot`` stays the primary's so the next
    restored turn re-resolves it.
    """
    if getattr(agent, "_fallback_activated", False):
        slot = getattr(agent, "_fallback_model_slot", None)
    else:
        slot = getattr(agent, "_model_slot", None)
    return slot if isinstance(slot, str) else ""


__all__ = ["adopt_slot", "apply_slot_at_init", "refresh_slot_for_turn", "served_slot"]
