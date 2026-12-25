"""Inbound events the holder has taken from the platform and no session host has acknowledged yet.

An event is kept by chat, not by host: when a chat moves to another computer, what the old one never acknowledged
goes to the new one. Every delivery carries the entry's ``bufferId`` and the host answers ``inbound_ack`` once it
has taken the event (contract section 3.2), so a host that reconnects gets exactly the unacknowledged tail, in the
order the platform gave it, and an acknowledged entry is never sent again.

In memory: a holder that restarts reads the platform's history instead (spec 4.6, "Messages during a move").
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Collection, Mapping, Optional

logger = logging.getLogger(__name__)

#: A chat: platform, guild (or ""), channel.
Chat = tuple[str, str, str]
#: Entries kept for chats nobody acknowledges for. Past it the oldest is dropped, and logged.
MAX_ENTRIES = 10_000


@dataclass(eq=False)
class Entry:
    buffer_id: str
    chat: Chat
    event: Mapping[str, Any]
    #: The link this entry was last written to. A new link (a reconnect, or another host) gets it again.
    sent_on: Optional[object] = None


class Buffer:
    def __init__(self, max_entries: int = MAX_ENTRIES) -> None:
        self._max, self._next = max_entries, 1
        self._entries: dict[str, Entry] = {}  # in arrival order

    def add(self, chat: Chat, event: Mapping[str, Any]) -> Entry:
        entry = Entry(str(self._next), chat, event)
        self._next += 1
        self._entries[entry.buffer_id] = entry
        if len(self._entries) > self._max:
            dropped = self._entries.pop(next(iter(self._entries)))
            logger.error("connector: buffer full (%d); the oldest unacknowledged event, %s, is dropped",
                         self._max, dropped.buffer_id)
        return entry

    def get(self, buffer_id: str) -> Optional[Entry]:
        return self._entries.get(buffer_id)

    def ack(self, buffer_id: str) -> bool:
        """Forget an entry its chat's host has taken. False for an id that is not held (a repeated ack)."""
        return self._entries.pop(buffer_id, None) is not None

    def unacked(self, chats: Collection[Chat]) -> list[Entry]:
        """What is still owed to *chats*, oldest first."""
        return [entry for entry in self._entries.values() if entry.chat in chats]
