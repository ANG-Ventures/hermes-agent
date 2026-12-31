"""The classic CLI's prompt history file (``.hermes_history``)."""

from __future__ import annotations

from prompt_toolkit.history import FileHistory


class MaskedFileHistory(FileHistory):
    """Keeps no card number on disk with ``security.mask_card_numbers_user_messages`` on. Up-arrow recall in the running
    CLI still gives what was typed."""

    def store_string(self, string: str) -> None:
        from agent.redact_cards import mask_user_message_content
        super().store_string(mask_user_message_content(string))
