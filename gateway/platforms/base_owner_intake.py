"""What an adapter reports to ``gateway.owner_reach``: a person did something, and whether every event is seen."""

from __future__ import annotations

from typing import Any

from gateway import owner_reach


class OwnerIntakeMixin:
    @property
    def intake_healthy(self) -> bool:
        """True only from an adapter that reports every inbound event from one place, while none may be missing."""
        return False

    def note_inbound(self, user_id: Any, kind: str) -> None:
        """Call where all input of the platform passes, before any filter, merge or queue. Never raises."""
        owner_reach.saw(self, user_id, kind)

    def note_intake_gap(self, why: str) -> None:
        """Events may be lost, or one came without saying who sent it."""
        owner_reach.gap(why)
