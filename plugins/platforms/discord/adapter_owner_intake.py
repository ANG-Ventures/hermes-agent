"""Who did something on Discord, read from the raw gateway socket, and gaps in that stream."""
from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterable
from typing import Any, Optional


_EPOCH_MS = 1420070400000
_VOICE_NOTE = 1 << 13
_WRITTEN_BY_A_PERSON = (0, 19)  # message types DEFAULT and REPLY; the rest are Discord's own notices or an app's
_FORWARD = 1  # message_reference.type


def _is_edit(data: dict) -> bool:
    """Of a MESSAGE_UPDATE. Discord sends the same event when it unfurls a link or somebody pins: no edit time then."""
    return bool(data.get("edited_timestamp") or ("content" in data and "edited_timestamp" not in data))


def _actor(event: str, data: dict) -> Any:
    for user in (data.get("author"), data.get("user"), (data.get("member") or {}).get("user")):
        if user:
            return user.get("id")
    return data.get("user_id") or (data.get("owner_id") if event == "THREAD_CREATE" else None)


def discord_receipts(raw: Any, desk: Any) -> Iterable[dict]:
    """The owner's message, edit or deletion in one frame of the gateway socket. A deletion names no author, and an
    edit can lack one: those are matched to a message that has a receipt."""
    if '"MESSAGE_' not in raw or not ('"MESSAGE_DELETE' in raw or '"MESSAGE_UPDATE"' in raw or any(i in raw for i in desk.ids)):
        return
    frame = json.loads(raw)
    event, data = frame.get("t"), frame.get("d") or {}
    if event in ("MESSAGE_DELETE", "MESSAGE_DELETE_BULK"):
        for gone in data.get("ids") or [data.get("id")]:
            if desk.knows(data["channel_id"], gone):
                yield desk.receipt(data["channel_id"], gone, event="retracted")
        return
    if event not in ("MESSAGE_CREATE", "MESSAGE_UPDATE") or data.get("webhook_id"):
        return
    author = data.get("author") or {}
    his = author.get("id") in desk.ids and not author.get("bot")
    if event == "MESSAGE_UPDATE":
        if _is_edit(data) and (his or not author and desk.knows(data["channel_id"], data["id"])):
            yield desk.receipt(data["channel_id"], data["id"], event="edited", sender_id=author.get("id"))
    elif his and data.get("type", 0) in _WRITTEN_BY_A_PERSON:
        forwarded = (data.get("message_reference") or {}).get("type") == _FORWARD or bool(data.get("message_snapshots"))
        yield desk.receipt(data["channel_id"], data["id"], sender_id=author["id"],
                           sent_at=((int(data["id"]) >> 22) + _EPOCH_MS) / 1000.0, forwarded=forwarded,
                           dm="guild_id" not in data,
                           kind="voice" if int(data.get("flags") or 0) & _VOICE_NOTE else "text", text=data.get("content") or "")


class DiscordOwnerIntakeMixin:
    _intake_session_open = False

    @property
    def intake_age(self: Any) -> Optional[float]:
        """Since the last heartbeat that Discord acknowledged was sent: events before it came ahead of the answer.
        Speech in a voice channel does not pass the gateway socket, so nothing is certain while in one."""
        client = self._client
        if not self._intake_session_open or self._voice_clients or not self._read_websocket_health(client)[0]:
            return None
        return time.perf_counter() - client.ws._keep_alive._last_ack + client.latency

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
            self._restart_recovery.open_gaps(time.time())  # the restart sweep reads every chat from its last seen message
            self._intake_session_open = True

        @client.event
        async def on_resumed() -> None:  # Discord replayed what was missed before sending this
            self._intake_session_open = True

        @client.event
        async def on_disconnect() -> None:
            self._intake_session_open = False

        @client.event
        async def on_socket_raw_receive(raw: Any) -> None:
            self.read_intake(self._note_frame, raw)
            self.read_receipts(discord_receipts, raw, self._live_message)

    async def _live_message(self: Any, channel_id: str, message_id: str) -> tuple[str, bool, str]:
        """The message as Discord's API shows it now: author id, written by a bot or webhook, words.
        The bot needs Read Message History in the channel."""
        data = await self._client.http.get_message(int(channel_id), int(message_id))
        author = data["author"]
        return author["id"], bool(author.get("bot") or data.get("webhook_id")), data["content"]

    def _note_frame(self: Any, raw: Any) -> None:
        """One frame as Discord sent it, before discord.py picks a handler for it."""
        ids = self.intake_owner_ids
        if not ids or not ('"MESSAGE_UPDATE"' in raw or any(i in raw for i in ids)):
            return
        frame = json.loads(raw)
        event, data = frame.get("t"), frame.get("d")
        if not event or not isinstance(data, dict):
            return
        actor = _actor(event, data)
        if event == "MESSAGE_UPDATE":
            if not _is_edit(data):
                return
            if actor is None:
                actor = next((m.author.id for m in self._client.cached_messages if str(m.id) == data.get("id")), None)
            if actor is None:
                self.note_intake_gap("a Discord edit without an author")
                return
        self.note_inbound(actor, event.lower())
