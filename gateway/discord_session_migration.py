"""Boot step: give every Discord session the key its channel's real type demands."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

logger = logging.getLogger("gateway.run")

_LOOKUP_CONCURRENCY = 8
_LOOKUP_TIMEOUT_S = 10


def _discord_chat_ids(entries: Any) -> list[str]:
    """The distinct chats of the Discord sessions in *entries*, in order."""
    chat_ids: dict[str, None] = {}
    for entry in entries:
        parts = entry.session_key.split(":")
        if len(parts) < 5 or parts[2] != "discord":
            continue
        chat_ids[entry.origin.chat_id if entry.origin is not None else parts[4]] = None
    return list(chat_ids)


async def migrate_discord_session_keys(session_store: Any, adapter: Any) -> None:
    """Merge the type-only aliases of each Discord chat's session key.

    Boot resume waits for this, so only chats whose type is not stored yet are looked up, and those side by
    side, bounded: one by one, 311 chats took the first resume decision to 68-75 s after the start."""
    started = time.monotonic()
    chat_ids = _discord_chat_ids(await asyncio.to_thread(session_store.snapshot_entries))
    chat_types: dict[str, str] = {
        chat_id: kind for chat_id in chat_ids if (kind := adapter.stored_chat_type(chat_id))}
    new = [chat_id for chat_id in chat_ids if chat_id not in chat_types]
    semaphore = asyncio.Semaphore(_LOOKUP_CONCURRENCY)

    async def _resolve(chat_id: str) -> None:
        async with semaphore:
            try:
                info = await asyncio.wait_for(adapter.get_chat_info(chat_id), _LOOKUP_TIMEOUT_S)
                if not info.get("error"):
                    chat_types[chat_id] = info.get("type")
            except Exception:
                logger.warning("Discord session migration lookup failed", exc_info=True)

    await asyncio.gather(*(_resolve(chat_id) for chat_id in new))
    resolved = time.monotonic()
    await asyncio.to_thread(session_store.migrate_discord_session_keys, chat_types)
    logger.info(
        "PHASE=discord_session_types chats=%d unstored=%d typed=%d lookup=%.2fs merge=%.2fs",
        len(chat_ids), len(new), len(chat_types), resolved - started, time.monotonic() - resolved)
