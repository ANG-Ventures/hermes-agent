"""A reply Discord's API did not take while the adapter stayed up.

``send_path_degraded`` waits in the delivery ledger for the adapter to be replaced, but discord.py reconnects by itself,
so nobody replaced it and the reply came with the next restart. Here the API is asked until it answers, and then what it
refused is sent. Asking spends none of a reply's tries, so however long the outage is, each reply still has them all.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import time
from typing import Any, Optional

from gateway.platforms.base import SendResult

logger = logging.getLogger(__name__)

_ASK_FIRST_S, _ASK_MAX_S, _ANSWER_S = 2.0, 15.0, 10.0
#: How long a try of a reply counts as posted once. Discord compares nonces with those of "the past few minutes"; the
#: same figure as for a reply behind a holder (``gateway.relay.holder_link.SEND_AGAIN_S``).
_POSTED_ONCE_S = 240.0


class DiscordSendRecoveryMixin:
    _client: Any
    _running: bool
    _background_tasks: set
    _resend_task: Optional[asyncio.Task] = None
    _reply_waits = False
    _post_refused = False  # the last post met an outage
    gateway_runner: Any

    async def _send_with_retry(self, chat_id: str, content: str, reply_to: Optional[str] = None, metadata: Any = None,
                               *args: Any, **kwargs: Any) -> SendResult:
        """Every try of one reply carries one ``send_key``: a part that arrived and was not answered is shown once. A
        failure names the key, for the ledger's own tries (``gateway.obligation_resend.send_again``)."""
        began, metadata = time.monotonic(), {"send_key": secrets.token_hex(16), **(metadata or {})}
        result = await super()._send_with_retry(  # ty: ignore[unresolved-attribute]  # the base adapter's
            chat_id, content, reply_to, metadata, *args, **kwargs)
        if not result.success:
            result.raw_response = {**(result.raw_response or {}), "send_key": metadata["send_key"],
                                   "once_until": began + _POSTED_ONCE_S}
        return result

    async def _finalize_delivery_obligation(self, obligation_id: str, result: Any, event: Any,
                                            delivery_adapter: Any) -> None:
        await super()._finalize_delivery_obligation(  # ty: ignore[unresolved-attribute]  # the base adapter's
            obligation_id, result, event, delivery_adapter)
        if (not result.success and result.error == "send_path_degraded"
                and isinstance(delivery_adapter, DiscordSendRecoveryMixin) and delivery_adapter._running):
            delivery_adapter._resend_when_discord_answers()

    def _note_posted(self) -> None:
        """Discord can answer and still refuse posts. Then the resends fail too, and a reply's last try is kept until a
        post of any kind shows that they are taken again."""
        if self._post_refused:
            self._post_refused = False
            if self._running and self.gateway_runner is not None:
                self._resend_when_discord_answers()

    def _resend_when_discord_answers(self) -> None:
        self._reply_waits = True  # also for a running task: its sweep may have read the ledger before this row
        if self._resend_task is None or self._resend_task.done():
            self._resend_task = asyncio.create_task(self._ask_then_resend(), name="discord-send-recovery")
            self._background_tasks.add(self._resend_task)
            self._resend_task.add_done_callback(self._background_tasks.discard)

    async def _ask_then_resend(self) -> None:
        from plugins.platforms.discord.adapter import discord

        wait = _ASK_FIRST_S
        while self._reply_waits:
            await asyncio.sleep(wait)
            if not self._running or self._client is None:
                return  # the adapter that replaces this one sends them
            wait = min(wait * 2, _ASK_MAX_S)
            with contextlib.suppress(Exception):  # health: allow BLE001 -- whatever it is, Discord did not answer
                async with asyncio.timeout(_ANSWER_S):
                    await self._client.http.request(discord.http.Route("GET", "/users/@me"))
                self._reply_waits, wait = False, _ASK_FIRST_S
                queued = await self.gateway_runner._redeliver_failed_obligations_for_platform(  # ty: ignore[unresolved-attribute]
                    self.platform, profile=getattr(self, "_owner_profile", None))  # ty: ignore[unresolved-attribute]
                logger.info("Discord answers again: %d waiting repl(ies) queued", queued)
