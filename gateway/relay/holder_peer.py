"""What a gateway knows of the Discord holder at the other end, over links and over its own restarts: which one it is,
since when there is no link, and who was told.

**Which one.** Nothing stops a second holder for one bot on another computer: it stores every message too, and gave them
all to a gateway whose forward was pointed at it later. Each holder's file has an id, and its ``descriptor`` frame says
that id and for how long the holder has run. A holder with another id that already ran while this gateway still had
its link to the last one is a second one: no link (:func:`second_holder`). One started after that is its successor.
Running times, not clocks: the two computers' clocks may differ.

**No link.** One that stays down was told to nobody: the gateway dialled again every few seconds and logged. After
``LINK_DOWN_PAGE_S`` it pages, once for each time the link goes.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from pathlib import Path
from typing import Any, Mapping, Optional

from gateway.relay.holder_pager import page_until_taken

logger = logging.getLogger("gateway.relay")

#: This gateway process, for the holder (``ConnectorServer``): another one with the same name is refused.
INSTANCE = secrets.token_hex(8)
_STARTED = time.monotonic()
#: The file in the home that keeps which holder the gateway was last linked to, and when.
LAST_HOLDER_FILE = "discord_holder_link.json"
#: No second holder by so little: this computer's clock is set by a moment now and then.
_SLACK_S = 1.0
#: How long there is no link before a person is paged.
LINK_DOWN_PAGE_S = 300.0


def up_s() -> float:
    return time.monotonic() - _STARTED


def _last_holder_path() -> Path:
    from hermes_constants import get_routing_process_hermes_home

    return Path(get_routing_process_hermes_home()) / LAST_HOLDER_FILE


def second_holder(about: Any) -> str:
    """Blocking. Why the holder that says *about* of itself (``{"id", "up_s"}``) gets no link; "" when it does. A holder
    of an older version says nothing of itself, and gets one."""
    from utils.files import read_json_or_empty

    if not isinstance(about, Mapping) or not isinstance(about.get("up_s"), (int, float)) or not about.get("id"):
        return ""
    last = read_json_or_empty(_last_holder_path())
    seen_at = last.get("seen_at")
    if last.get("id") in (None, about["id"]) or not isinstance(seen_at, (int, float)):
        return ""
    if time.time() - about["up_s"] > seen_at - _SLACK_S:
        return ""
    return (f"it is a second holder ({about['id']}) for this bot: it was running already when this gateway still had its "
            f"link to another one ({last['id']}), so it holds messages that were answered. Stop one of the two. To go on "
            f"with this one, move its connector/holder-<bot_id>.db away and restart it")


def note_holder(about: Any, at: float) -> None:
    """Blocking. This gateway had a link to the holder *about* at the time *at*."""
    from utils.files import atomic_json_write

    if isinstance(about, Mapping) and about.get("id"):
        try:
            atomic_json_write(_last_holder_path(), {"id": str(about["id"]), "seen_at": at})
        except OSError as failed:
            logger.warning("relay: not written which Discord holder this gateway is linked to: %s", failed)


class LinkWatch:
    """Since when this process has no link to its holder, over every transport it makes meanwhile."""

    def __init__(self) -> None:
        self.why = ""
        self._paging: Optional[asyncio.Task[None]] = None

    def down(self, url: str, why: object) -> None:
        """There is no link, or a dial failed: *why*, the latest of which the page says."""
        self.why = str(why)
        if self._paging is None or self._paging.get_loop() is not asyncio.get_running_loop():
            self._paging = asyncio.get_running_loop().create_task(self._page(url), name="relay-holder-link-down")

    def up(self) -> None:
        if self._paging is not None:
            self._paging.cancel()
        self._paging, self.why = None, ""

    async def _page(self, url: str) -> None:
        from gateway.relay.holder_switch import process_has_holder

        key = f"link-down-{int(time.time())}"
        await asyncio.sleep(LINK_DOWN_PAGE_S)
        if not process_has_holder():  # switched back to a connection of its own meanwhile
            return
        text = (f"Discord gateway: no link to its connection holder at {url} for {LINK_DOWN_PAGE_S / 60:.0f} minutes. "
                f"The bot answers nobody; messages wait at the holder, if that still runs. Last reason: "
                f"{self.why[:300]}. Check the holder and the ssh forward to it.")
        logger.error("relay: %s", text)  # health: allow HX017 -- the page's own words; no message is in it
        await page_until_taken(key, text, log=logger)


LINK = LinkWatch()
