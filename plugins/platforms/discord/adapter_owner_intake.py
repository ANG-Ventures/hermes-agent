"""Who did something on Discord, read from the raw gateway socket, and gaps in that stream."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from gateway.owner_reach import owner_ids


def _actor(event: str, data: dict) -> Any:
    for user in (data.get("author"), data.get("user"), (data.get("member") or {}).get("user")):
        if user:
            return user.get("id")
    return data.get("user_id") or (data.get("owner_id") if event == "THREAD_CREATE" else None)


class DiscordOwnerIntakeMixin:
    _intake_session_open = False

    @property
    def intake_healthy(self: Any) -> bool:
        """Speech in a voice channel does not pass the gateway socket, so nothing is certain while in one."""
        return self._intake_session_open and not self._voice_clients and self._read_websocket_health(self._client)[0]

    async def _wait_for_resolved_usernames(self: Any) -> None:
        """Until raw usernames in DISCORD_ALLOWED_USERS are swapped for numeric IDs (otherwise
        on_message's author.id lookup can miss)."""
        if not self._ready_event.is_set():
            try:
                await asyncio.wait_for(self._ready_event.wait(), timeout=30.0)
            except TimeoutError:
                pass

    def _register_owner_intake(self: Any, client: Any) -> None:
        @client.event
        async def on_connect() -> None:  # a new session: whatever came since the last one is lost
            self.note_intake_gap("new Discord session")
            self._intake_session_open = True

        @client.event
        async def on_resumed() -> None:  # Discord replayed what was missed before sending this
            self._intake_session_open = True

        @client.event
        async def on_disconnect() -> None:
            self._intake_session_open = False

        @client.event
        async def on_socket_raw_receive(raw: Any) -> None:
            self._note_frame(raw)

    def _note_frame(self: Any, raw: Any) -> None:
        """One frame as Discord sent it, before discord.py picks a handler for it."""
        ids = owner_ids("discord")
        if not ids or not ('"MESSAGE_UPDATE"' in raw or any(i in raw for i in ids)):
            return
        frame = json.loads(raw)
        event, data = frame.get("t"), frame.get("d")
        if not event or not isinstance(data, dict):
            return
        actor = _actor(event, data)
        if event == "MESSAGE_UPDATE":
            # Discord sends the same event when it unfurls a link or somebody pins: no edit time then.
            if not (data.get("edited_timestamp") or ("content" in data and "edited_timestamp" not in data)):
                return
            if actor is None:
                actor = next((m.author.id for m in self._client.cached_messages if str(m.id) == data.get("id")), None)
            if actor is None:
                self.note_intake_gap("a Discord edit without an author")
                return
        self.note_inbound(actor, event.lower())
