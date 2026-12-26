"""Discord's inbound side: our Discord adapter, with its events sent to a session host instead of a local agent.

The adapter keeps everything it does before a turn: admission, mention rules, threads, attachment download, text
batching, history backfill. Only its last step, ``handle_message``, is replaced.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable

from fabric.connector.core.contract import CONTRACT_VERSION, event_to_wire
from gateway.platforms.event import MessageEvent
from gateway.relay.descriptor import CapabilityDescriptor

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class InboundEvent:
    """One admitted Discord event: the key the native adapter would run it under, and its wire form."""

    session_key: str
    event: MessageEvent
    wire: dict[str, Any]

    @property
    def message_ids(self) -> list[str]:
        """The Discord messages in it: the adapter joins the parts of a long one."""
        joined = getattr(self.event, "_constituent_message_ids", None)
        return joined or [str(self.event.message_id)] if self.event.message_id else []


#: Takes an event over. Raising means it was not taken.
Sink = Callable[[InboundEvent], Awaitable[None]]


def discord_descriptor(max_message_length: int, supported_ops: Iterable[str]) -> CapabilityDescriptor:
    """What a session host may ask of Discord. *supported_ops* must not be empty: a host reads an empty list as the
    legacy set (send, edit, typing, follow_up)."""
    ops = tuple(supported_ops)
    if not ops:
        raise ValueError("name the operations the outbound side implements")
    return CapabilityDescriptor(
        contract_version=CONTRACT_VERSION, platform="discord", label="Discord",
        max_message_length=max_message_length, supports_draft_streaming=False, supports_edit=True,
        supports_threads=True, markdown_dialect="discord", len_unit="chars", emoji="🎮", supports_context=True,
        supported_ops=ops)


class DiscordInbound:
    """Redirects *adapter* (a ``DiscordAdapter`` built from the bot's own platform config) to *sink*.

    *share_file* is :meth:`ConnectorServer.share_file`. The session key is the adapter's own derivation, so the
    config's ``group_sessions_per_user`` and ``thread_sessions_per_user`` count here as they do natively.
    """

    def __init__(self, adapter: Any, share_file: Callable[[str], str], sink: Sink) -> None:
        self._adapter, self._share_file, self._sink = adapter, share_file, sink
        # Messages, slash commands, text batches and recovered messages all end in ``self.handle_message``.
        adapter.handle_message = self._take

    async def _take(self, event: MessageEvent) -> None:
        event._gateway_accepted = False
        self._adapter.canonicalize_session_source(event.source)
        if self._adapter._drop_unresolved(event):
            return
        key = self._adapter._event_session_key(event)
        try:
            await self._sink(InboundEvent(key, event, event_to_wire(event, self._share_file)))
        except Exception:
            logger.error("connector: Discord message %s was not handed over", event.message_id)
            raise
        event._gateway_accepted = True
