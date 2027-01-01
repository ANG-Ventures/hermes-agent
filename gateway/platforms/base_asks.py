"""Questions nobody waits for (``clarify(wait=false)``), as an adapter posts them; the records are ``gateway/ask_store.py``."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from gateway import ask_store, ask_taps

if TYPE_CHECKING:
    from gateway.platforms.base import SendResult
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource


def reply_reached_turn(runner: Any, event: Any) -> None:
    """The one place a reply closes the question it answers: a turn has its words now. Called as the agent
    run starts on *event* (its own turn or a queued follow-up's) or takes it in (steer, redirect), so after
    every gate that can refuse it. Accepting the message earlier proves nothing: a paused, muted or
    draining gateway still drops it, and the question must stay open then."""
    if getattr(event, "native_reply", None) and not event.internal:
        if adapter := runner._delivery_adapter_for(event.source):
            adapter.close_replied_ask(event)


# A form pings once: its first message carries ``metadata["is_approval_prompt"]``, which Telegram's "important" mode lets
# ring, the later ones ``metadata["silent"]``, sent without a notification. False = every question pings.
LATER_QUESTIONS_SILENT = True


class AsksMixin:
    send: Any
    _asks_dir: Path
    # The platform's module of question messages with lasting buttons (``send``, ``redraw``, ``MESSAGE_IDS_PER_CHAT``), e.g.
    # ``plugins/platforms/telegram/ask_buttons.py``; None where a chat has no such buttons.
    _ask_cards: Any = None

    async def send_ask(
        self, chat_id: str, questions: list[dict], *, source: SessionSource, session_key: str,
        metadata: Optional[dict[str, Any]] = None) -> SendResult:
        """Post ``questions``: each has ``question``, ``choices``, ``irreversible`` and ``prefix`` (``"2. "`` when
        there are several). The answer is the user's next ordinary message. With ``_ask_cards``: one message per
        question, with buttons that never expire; questions whose buttons cannot be used share one typed message.
        Returns the first failure, else the first message, whose ``raw_response["questions"]`` are the questions it holds."""
        typed, results = [], []

        def routed() -> dict[str, Any]:
            reached = LATER_QUESTIONS_SILENT and any(sent.success for sent, _held in results)
            return {**(metadata or {}), "silent" if reached else "is_approval_prompt": True}

        for question in questions:
            sent = await self._ask_cards.send(
                self, chat_id, question, source=source, session_key=session_key, metadata=routed()
            ) if self._ask_cards else None
            if sent is None:
                typed.append(question)
            else:
                results.append((sent, [question]))
        if typed:
            results.append((await self._send_typed_ask(
                chat_id, typed, source=source, session_key=session_key, metadata=routed()), typed))
        result, held = next((r for r in results if not r[0].success), results[0])
        raw = result.raw_response if isinstance(result.raw_response, dict) else {}
        result.raw_response = {**raw, "questions": held}
        return result

    async def _send_typed_ask(
        self, chat_id: str, questions: list[dict], *, source: SessionSource, session_key: str,
        metadata: Optional[dict[str, Any]]) -> SendResult:
        """Numbered text, each question's choices under it."""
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
        return self._ask_cards is not None and ask_taps.enabled(self)

    def close_replied_ask(self, event: MessageEvent) -> None:
        """Close the question whose message *event* replies to, if its sender is the one it asks."""
        if self._ask_cards is not None:
            per_chat = self._ask_cards.MESSAGE_IDS_PER_CHAT
            ask_taps.close_replied(self, event, chat_id=str(event.source.chat_id) if per_chat else None)

    async def redraw_asks(self, records: list[dict]) -> None:
        """Show the current state of saved questions whose record names a ``message_id``."""
        if self._ask_cards is not None:
            await self._ask_cards.redraw(self, records)
