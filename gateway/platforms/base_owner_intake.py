"""What an adapter reports to ``gateway.owner_reach``: a person did something, and how far its input was read."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any, Optional

from gateway import owner_reach, owner_receipts
from gateway.config import Platform


class OwnerIntakeMixin:
    platform: Platform

    @property
    def intake_age(self) -> Optional[float]:
        """Seconds since everything people had sent was certainly read here; None: unknown. Only an adapter that
        reports every inbound event from one place may give a number."""
        return None

    @property
    def intake_owner_ids(self) -> frozenset[str]:
        """The owner's user ids on this platform; empty while owner reach is off."""
        return owner_reach.owner_ids(self.platform.value)

    def read_intake(self, read: Callable[..., None], *args: Any) -> None:
        """Run ``read(*args)``, the adapter's own look at raw input. Never raises: a failure counts as a gap."""
        owner_reach.read_input(read, *args)

    def read_receipts(self, reader: Callable[..., Iterable[dict]], raw: Any,
                      read_back: Optional[owner_receipts.ReadBack] = None) -> None:
        """Sign a receipt of each message of the owner in ``raw``, the platform's own event. Call it only where the
        transport hands the event over, never with text or an event built here. ``read_back``: ask the platform's API for a
        message by chat and message id; a message it does not confirm gets no receipt. Never raises."""
        owner_receipts.read(self, reader, raw, read_back)

    def note_inbound(self, user_id: Any, kind: str, idle: float = 0.0) -> None:
        """Call where all input of the platform passes, before any filter, merge or queue. ``idle``: how many seconds
        ago it was, for input that the platform repeats at a connect. Never raises."""
        owner_reach.saw(self, user_id, kind, idle)

    def note_intake_gap(self, why: str) -> None:
        """Events may be lost, or one came without saying who sent it. Never raises."""
        owner_reach.gap(why)
