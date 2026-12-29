"""Record the owner's plain answer in an ask's own inbox post without a model turn (``gateway.owner_inbox.fast_close``).

A model turn takes half a minute to run one ``approve.py close``. When his typed message can only be the answer, the
gateway runs that command itself: a decision's message is one option key ("A", "rec b"); an approval's goes to ``close``
as it is, whose own grammar takes a clear yes or no and refuses the rest. ``close`` reads the message back from Discord,
so nothing here vouches for his words.

Only the first message of a post qualifies. Once a session has talked with him there, a bare "yes" can answer that
session's question instead of the ask. Everything not recorded goes on to the model turn.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from gateway import owner_inbox_note
from gateway.config import Platform
from gateway.platforms.event import MessageType

logger = logging.getLogger(__name__)

CLOSE_CAP_S = 20.0
HUNG_S = 900  # over the sum of the limits approve.py sets on its own steps
_ONE_KEY = re.compile(r"(?:(?:rec|option|pick)\s+)?([a-z0-9]{1,16})[.!]?", re.IGNORECASE)
# Closes that may still run after their cap: a collected subprocess transport kills its child.
_running: set[asyncio.Task] = set()


async def reply(runner: Any, event: Any, session_key: str) -> str | None:
    """The line to post when *event* was recorded as the answer, or None: the message takes its normal way."""
    if not _typed_by_owner(event) or runner._is_session_running(session_key):
        return None
    try:
        if await runner.async_session_store.peek_session_id(session_key) or not await asyncio.to_thread(_enabled):
            return None
        async with asyncio.timeout(owner_inbox_note.LOOKUP_CAP_S):
            asks = await owner_inbox_note.open_asks(str(event.source.chat_id))
        if (reading := _reading(asks, event)) is None:
            return None
        line = await _close(asks[0]["id"], event, reading)
    except Exception as exc:  # health: allow BLE001 -- a shortcut: whatever fails, the owner's turn must run
        logger.debug("owner inbox: no fast close, the model turn takes the message: %r", exc)
        return None
    if line:
        await _remember(runner, event, line)
    return line


def _typed_by_owner(event: Any) -> bool:
    """One Discord message that he typed himself, with nothing attached, offered to the gateway for the first time."""
    from gateway.session_ingress import executing_admission
    return bool(
        event.source.platform is Platform.DISCORD and event.message_type is MessageType.TEXT and event.message_id
        and event.text.strip() and not event.media_urls and not event.inbound_merged and not event.get_command()
        and event.allow_gateway_control and not getattr(event, "_fifo_only", False) and not executing_admission.get()
        and owner_inbox_note.from_owner(event))


def _enabled() -> bool:
    from gateway.run import _load_gateway_config
    from utils import is_truthy_value
    inbox = (_load_gateway_config().get("gateway") or {}).get("owner_inbox") or {}
    return is_truthy_value(inbox.get("fast_close"), default=True)


def _reading(asks: list[dict], event: Any) -> str | None:
    """The option key he chose, "" when ``close`` itself must read his words, None when this takes a model."""
    if len(asks) != 1 or asks[0]["state"] != "open" or owner_inbox_note.forum_post(asks[0]) != str(event.source.chat_id):
        return None
    if asks[0]["class"] != "decision":
        return ""
    named = _ONE_KEY.fullmatch(event.text.strip())
    keys = {option["key"].lower(): option["key"] for option in asks[0]["options"]}
    return keys.get(named[1].lower()) if named else None


async def _close(ask_id: str, event: Any, reading: str) -> str | None:
    """Run ``approve.py close``. A close that outlives the cap is left to finish: killed between its steps, it would
    leave an answer in the ledger that no session was woken for."""
    started = time.monotonic()
    source = f"discord:{event.source.chat_id}:{event.message_id}"
    proc = await owner_inbox_note.start_approve(
        "close", "--id", ask_id, "--via", "forum", "--source-msg", source, *(["--reading", reading] if reading else []))
    said: list[str] = []
    task = asyncio.create_task(_listen(proc, said))
    _running.add(task)
    task.add_done_callback(_running.discard)
    await asyncio.wait({task}, timeout=CLOSE_CAP_S)
    recorded = f"approve: {ask_id} answered via forum" in said
    logger.info("owner inbox: %s %s in %.1fs", ask_id, "recorded without a model turn" if recorded else
                "not recorded, the model turn takes it", time.monotonic() - started)
    if not recorded:
        return None
    answer = reading or " ".join(event.text.split()).rstrip(" .!")
    woken = any(line.startswith("wake: done") for line in said)
    return f"Recorded: {answer}. " + (
        "The asking session has it." if woken else "It has not reached the asking session yet.")


async def _listen(proc: asyncio.subprocess.Process, said: list[str]) -> None:
    assert proc.stdout is not None
    try:
        async with asyncio.timeout(HUNG_S):
            async for line in proc.stdout:
                said.append(line.decode("utf-8", "replace").strip())
            await asyncio.wait_for(proc.wait(), timeout=HUNG_S)
    except TimeoutError:
        logger.warning("owner inbox: a close ran for %d s and is ended", HUNG_S)
    finally:
        if proc.returncode is None:
            proc.kill()


async def _remember(runner: Any, event: Any, line: str) -> None:
    """Put both messages in the post's session, as a turn would: a later "no, B" has its context, and the backfill after
    a restart, which asks the transcripts what was handled, does not run the answer again."""
    try:
        store = runner.async_session_store
        session_id = (await store.get_or_create_session(event.source)).session_id
        await store.append_to_transcript(session_id, {
            "role": "user", "content": event.text, "timestamp": event.timestamp.timestamp(),
            "message_id": str(event.message_id)})
        await store.append_to_transcript(session_id, {"role": "assistant", "content": line, "timestamp": time.time()})
    except Exception:  # health: allow BLE001 -- the answer is recorded; he must still read that it is
        logger.warning("owner inbox: the recorded answer is not in the post's transcript", exc_info=True)
