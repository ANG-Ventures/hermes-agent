"""Telegram's update offset, moved only past what a session host has acknowledged.

A getUpdates call confirms every update below its ``offset``: Telegram then forgets them. The library names the
update after the last one it read. Here the request names the oldest update still owed to a session host instead, so
Telegram keeps that one, and all after it, for whoever reads next: this holder or the one that replaces it.

Telegram answers such a call at once with everything from that offset on. What this process already has is taken out
of the answer, and an answer with nothing new in it is held back for a moment, or until something is acknowledged.

Limit: Telegram hands out at most 100 updates from the offset. When 100 wait behind one nobody acknowledges, newer
ones stay on Telegram's servers (for up to 24 hours); that is logged.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger(__name__)

#: The most updates one getUpdates call returns.
WINDOW = 100
#: The wait before asking again when Telegram had only updates this process already has.
ASK_AGAIN_S = 1.0


@dataclass(eq=False)
class _Update:
    chat: str = ""
    begun: bool = False
    over: bool = False
    handed: bool = False
    owed: set[int] = field(default_factory=set)  # the handed events that carry it and are not acknowledged


class UpdateOffsets:
    """The updates read from Telegram and not yet confirmed to it.

    An update is settled once the adapter is done with it, the adapter holds no input back for a batch
    (*batching*), and every event it went into is acknowledged. One that became no event is settled the same way.
    """

    def __init__(self, batching: Callable[[], bool]) -> None:
        self._batching = batching
        self._known: dict[int, _Update] = {}
        self._changed = asyncio.Event()
        self._refused = self._full = False

    # -- the adapter's side -------------------------------------------------------------------------------------------
    def begin(self, update_id: int, chat: str) -> None:
        update = self._known.setdefault(update_id, _Update())
        update.begun, update.chat = True, chat

    def end(self, update_id: int) -> None:
        self._known[update_id].over = True
        self._changed.set()

    def forget(self, update_id: int) -> None:
        """Its handling was cut short: the next reader starts it anew."""
        self._known.pop(update_id, None)

    def hand(self, event: int, chat: str, update_id: Optional[int]) -> None:
        """*event* goes to a session host. It carries *update_id*, and what else of its chat went into no event yet:
        the adapter joins the parts of a long text, an album, and a comment with the file it is about."""
        for known_id, update in self._known.items():
            if known_id == update_id or (update.begun and not update.handed and update.chat == chat):
                update.handed = True
                update.owed.add(event)

    def acknowledged(self, event: int) -> None:
        for update in self._known.values():
            update.owed.discard(event)
        self._changed.set()

    # -- Telegram's side ----------------------------------------------------------------------------------------------
    def offset(self, asked: Optional[int]) -> Optional[int]:
        """The offset to send where the library *asked* for one. It asks for nothing below what it has queued, so
        an update from there on that nobody began was lost with an earlier connection, and may be read again."""
        for update_id in [i for i, update in self._known.items() if not update.begun and i >= (asked or 0)]:
            del self._known[update_id]
        return min([asked, *self._owed()]) if asked else asked

    def _owed(self) -> list[int]:
        batching = self._batching()
        return [i for i, update in self._known.items() if batching or update.owed or not update.over]

    @property
    def holding(self) -> bool:
        """Is an update kept on Telegram's servers that this process has read?"""
        return bool(self._owed())

    def read(self, offset: Optional[int], update_ids: Iterable[int]) -> set[int]:
        """Telegram answered a call for *offset* with *update_ids*. Which of them are new here?"""
        for update_id in [i for i in self._known if i < (offset or 0)]:
            del self._known[update_id]
        new = {i for i in update_ids if i not in self._known}
        self._known.update((i, _Update()) for i in new)
        return new

    def hold(self, request: Any) -> Any:
        """*request* (the library's request object for getUpdates), made to send :meth:`offset`. Its class is
        swapped, as the adapter does for its own instruments: these objects take no new attributes."""
        offsets = self

        class HeldOffsetRequest(type(request)):
            __slots__ = ()

            async def do_request(self, *args: Any, request_data: Any = None, **kwargs: Any) -> tuple[int, bytes]:
                asked = request_data.parameters.get("offset") if request_data else None
                offset = offsets.offset(asked)
                if offset != asked:
                    request_data = type(request_data)([
                        dataclasses.replace(parameter, value=offset) if parameter.name == "offset" else parameter
                        for parameter in request_data._parameters])
                status, payload = await super().do_request(*args, request_data=request_data, **kwargs)
                return status, await offsets._answer(asked, offset, status, payload)

        request.__class__ = HeldOffsetRequest
        return request

    async def _answer(self, asked: Optional[int], offset: Optional[int], status: int, payload: bytes) -> bytes:
        """The answer the library gets to see: only updates this process has not read before."""
        if status == 409 and not self._refused:
            logger.error("connector: Telegram refused this reader: another process reads the same bot, or a webhook "
                         "is set. Said once until reading works again. Telegram: %s", payload.decode(errors="replace"))
        self._refused = status == 409 or (self._refused and status != 200)
        if status != 200:
            return payload
        updates = json.loads(payload)["result"]
        new = self.read(offset, [update["update_id"] for update in updates])
        full = len(updates) >= WINDOW and not new
        if full and not self._full:
            logger.error("connector: %d updates wait behind update %s, which no session host has acknowledged; "
                         "Telegram gives out no newer one until it is", len(updates), offset)
        self._full = full
        if len(new) == len(updates):
            return payload
        if not new:
            self._changed.clear()
            if self.offset(asked) == offset:
                try:
                    await asyncio.wait_for(self._changed.wait(), ASK_AGAIN_S)
                except TimeoutError:
                    pass
        return json.dumps({"ok": True, "result": [u for u in updates if u["update_id"] in new]}).encode()
