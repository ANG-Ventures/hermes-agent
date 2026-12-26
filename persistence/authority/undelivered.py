"""Undelivered delivery obligations: the bound on rows no resend will deliver, and the read behind the gateway's failed-day report.

Part of the delivery-obligation ledger (:mod:`persistence.authority.coordination`). The prune keeps at most :data:`OBLIGATION_MAX_UNDELIVERED_ROWS` rows that no resend will deliver, evicts them before replies still owed, and abandons a ``failed`` row past the stale cutoff even while its owner lives.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional, Protocol

__all__ = ["OBLIGATION_MAX_UNDELIVERED_ROWS", "UndeliveredChat", "UndeliveredChatReads", "is_unresendable"]

#: How many of the ledger's rows may be ones no resend will deliver: replies to deleted chats once filled 408 of the 500 rows and left 27 minutes of delivered history.
OBLIGATION_MAX_UNDELIVERED_ROWS = 100

# The Discord adapter's dead-channel cache refusal, exactly as it writes it (plugins/platforms/discord/adapter.py).
_DISCORD_DEAD_CACHE_RE = re.compile(r"Unknown Channel \d+ \(deleted; cached 404 10003\)")


def is_unresendable(platform: Any, last_error: Any, attempts: Any, *, max_attempts: int,
                    error_kind: Optional[str] = None) -> bool:
    """A ``failed`` row no resend will deliver: its attempts are spent, or its Discord channel is deleted (the adapter's dead-channel cache refuses every resend). A reversible denial (bot blocked, missing permission) is still owed: the boot sweep resends it once access is restored."""
    return int(attempts or 0) >= max_attempts or (
        str(platform or "").lower() == "discord" and (
            error_kind == "not_found" if error_kind else bool(_DISCORD_DEAD_CACHE_RE.fullmatch(str(last_error or "")))))


@dataclass(frozen=True, slots=True)
class UndeliveredChat:
    """How many replies to one chat ended undelivered, with the greatest of their error texts (``None`` when none has one)."""

    platform: str
    chat_id: str
    count: int
    last_error: Optional[str]


class UndeliveredChatReads(Protocol):
    """The undelivered-reply read the coordination repository serves."""

    def list_undelivered_chats(self, *, since: float) -> tuple[UndeliveredChat, ...]:
        """One read: the chats with ``failed`` or ``abandoned`` obligations created at or after ``since``, most rows first (ties by platform, then chat id)."""
        ...
