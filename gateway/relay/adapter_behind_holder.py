"""What ``RelayAdapter`` does only when the other end of its link is a Discord holder (``to_holder``)."""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from gateway.relay import begun_commands, holder_access
from gateway.relay.media import to_holder
from gateway.session_ingress_live_turn import let_go

FILES_LOST_LINE = ("⚠️ {count} file(s) of a message here could not be fetched, and only its text was read. "
                   "Please send them again.")


class BehindHolderMixin:
    _transport: Any = None
    _background_tasks: set
    _access_told: Optional[asyncio.Task[None]] = None  # ``holder_access.keep_told``

    def _tell_who_may_talk(self) -> None:
        if to_holder(self._transport) and self._access_told is None:
            self._access_told = asyncio.create_task(holder_access.keep_told(self._transport), name="relay-holder-access")

    def _end_telling(self) -> None:
        if self._access_told is not None:
            self._access_told.cancel()
            self._access_told = None

    async def _may_not_talk(self, event: Any) -> bool:
        return to_holder(self._transport) and await asyncio.to_thread(holder_access.refuses, event)

    def _leave_files_for_lane(self, event: Any, runner: Any) -> bool:
        """Whether *event*'s files are fetched in its chat's own lane (:meth:`fetch_files`): on the task that reads the
        link, one slow file held up every other chat and every answer to a send."""
        if not to_holder(self._transport) or getattr(runner, "session_authority", None) is None:
            return False
        event._files_at_holder = bool(event.media_urls)
        return True

    async def note_command_starts(self, event: Any) -> bool:
        """A typed command is about to act: a holder forgets it first, so a gateway killed now does not run it again.
        With the link down the holder hears nothing of it, so it is written down here as well (``begun_commands``)."""
        if to_holder(self._transport):
            await asyncio.to_thread(begun_commands.note_begun, event)
        await let_go(event)
        return True

    def note_inbound_settled(self, event: Any) -> None:
        """The gateway is done with *event* and no transcript row will say so, or has stored it for the next process."""
        task = asyncio.get_running_loop().create_task(let_go(event))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    note_inbound_stored = note_inbound_settled

    async def _localize_inbound_media(self, event) -> None:
        """Download connector attachments, retaining metadata for each surviving file."""
        from gateway.relay.adapter_inbound_media import localize_inbound_media

        client = self._get_media_client  # ty: ignore[unresolved-attribute]  # the adapter's
        if not to_holder(self._transport):
            await localize_inbound_media(event, client)
            return
        link = getattr(event, "_relay_link", None)
        lost = await localize_inbound_media(event, client, lambda: link is None or link is self._transport._ws)
        if lost:
            self._tell_later(event, FILES_LOST_LINE.format(count=lost))

    async def fetch_files(self, event) -> None:
        """The files of an event from a Discord holder, fetched in its chat's turn (``_on_inbound`` left them)."""
        if getattr(event, "_files_at_holder", False):
            await self._localize_inbound_media(event)
            event._files_at_holder = False

    def _tell_later(self, event, line: str) -> None:
        """Say *line* in the chat of *event*, beside what goes on there."""
        send, metadata = self._send_with_retry, self._prompt_reply_metadata(event)  # ty: ignore[unresolved-attribute]  # the adapter's
        task = asyncio.get_running_loop().create_task(send(event.source.chat_id, line, metadata=metadata))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
