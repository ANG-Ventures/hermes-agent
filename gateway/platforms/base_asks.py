"""Questions nobody waits for (``clarify(wait=false)``), as an adapter posts them; the records are ``gateway/ask_store.py``."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from gateway import ask_store
from gateway.kanban_wake_freshness import note_in_turn

if TYPE_CHECKING:
    from gateway.platforms.base import SendResult
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource


def reply_reached_turn(runner: Any, event: Any) -> None:
    """The one place a reply closes the question it answers: a turn has its words now. Called as the agent
    run starts on *event* (its own turn or a queued follow-up's) or takes it in (steer, redirect), so after
    every gate that can refuse it. Accepting the message earlier proves nothing: a paused, muted or
    draining gateway still drops it, and the question must stay open then. A kanban wake is noted for the same
    reason (``was_in_turn``)."""
    note_in_turn(event)
    if getattr(event, "native_reply", None) and not event.internal:
        if adapter := runner._delivery_adapter_for(event.source):
            adapter.close_replied_ask(event)


class AsksMixin:
    send: Any
    _asks_dir: Path

    async def send_ask(
        self, chat_id: str, questions: list[dict], *, source: SessionSource, session_key: str,
        metadata: Optional[dict[str, Any]] = None) -> SendResult:
        """Post ``questions``: each has ``question``, ``choices``, ``irreversible`` and ``prefix`` (``"2. "`` when
        there are several). The answer is the user's next ordinary message. Default: numbered text, each question's
        choices under it; adapters with lasting buttons override."""
        result = await self.send(chat_id=chat_id, content=ask_store.typed_text(questions), metadata=metadata)
        if result.success:
            await asyncio.to_thread(
                ask_store.save_typed, self._asks_dir, questions, session_key=session_key,
                user_id="" if source.is_bot else source.user_id)  # a bot that started the turn is not who is asked
        return result

    async def chat_link(self, chat_id: str) -> str:
        """A web link that opens the chat, ``""`` where the platform has none."""
        return ""

    @property
    def asks_have_buttons(self) -> bool:
        """Whether ``send_ask`` posts buttons that stay live, so a question answered in words must be closed."""
        return False

    def close_replied_ask(self, event: MessageEvent) -> None:
        """Close the question whose message *event* replies to, if its sender is the one it asks."""

    async def redraw_asks(self, records: list[dict]) -> None:
        """Show the current state of saved questions whose record names a ``message_id``."""
