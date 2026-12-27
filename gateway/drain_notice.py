"""What a draining gateway answers to a message it does not run."""

from __future__ import annotations

from typing import Any, Optional

from agent.i18n import t
from gateway.platforms.base import EphemeralReply


def drain_notice(runner: Any, event: Any, key: str) -> Optional[EphemeralReply]:
    """The ``gateway.busy.<key>`` notice for a person; nothing for an internal turn.

    Ephemeral (with no auto-delete) because it is no turn's answer: in the delivery ledger it would read
    as one, and the next boot would clear ``resume_pending`` of the turn the drain cut."""
    if getattr(event, "internal", False):
        return None
    return EphemeralReply(t(f"gateway.busy.{key}", action=runner._status_action_gerund()), ttl_seconds=0)
