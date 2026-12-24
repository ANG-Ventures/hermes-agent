"""Which inbound Telegram updates core treats as messages to the bot."""

import time
from typing import Any, Optional


def effective_update_message(update: Any) -> Optional[Any]:
    """Message-like payload for normal messages and channel posts (``update.channel_post``).

    Business updates (``business_message`` / ``edited_business_message``) are the owner's own chats
    with third parties, relayed because the bot is connected as a Telegram Business chatbot. They are
    never a DM to the bot: answering one as the owner's command sends the reply to the contact. Core
    drops them; a Business plugin claims them in an earlier handler group. Guest updates
    (``guest_message``) come from chats the bot is not in and are dropped the same way.
    """
    message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if message is not None and any(
            message is getattr(update, field, None)
            for field in ("business_message", "edited_business_message", "guest_message")):
        return None
    return message


class TelegramIntakeHealthMixin:
    _webhook_mode: bool
    _updates_read_at: Optional[float] = None  # when the last answered getUpdates was asked for (monotonic)
    _updates_received_total: int
    _updates_dispatched_total: int

    def note_update(self: Any, update: Any) -> None:
        """Every update, first thing in ``process_update``."""
        user = update.effective_user
        if user is None or getattr(update.effective_message, "sender_chat", None) is not None:
            self.note_intake_gap("a Telegram update without a person")  # a channel post, an anonymous admin
        else:
            self.note_inbound(user.id, "update")

    @property
    def intake_age(self: Any) -> Optional[float]:
        """An answer holds what came before its request, once nothing it brought still waits for a handler.
        In webhook mode nothing tells whether Telegram still holds updates back."""
        if (not self.is_connected or self.send_path_degraded or self._webhook_mode or self._updates_read_at is None
                or self._updates_received_total > self._updates_dispatched_total):
            return None
        return time.monotonic() - self._updates_read_at
