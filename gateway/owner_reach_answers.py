"""His answer by text to a chat question: the control-socket verb ``owner-answer``.

Each text about a chat question carries a code (``owner_reach``; Q12). The host's one reader of his texts
(``scripts/approvals/inbox_asks.py`` under the root home) stores a text that names a code and hands it over here, to the
gateway that sent the question. While the agent still waits, his words end the wait; after that they arrive as a wake in
the chat that asked. Nothing here reads the words: the agent gets them as he wrote them, with the reference of each text.

Codes live in owner reach's ledger, so they outlive a restart: a ``would_text`` row gives one out, before the text is
sent; ``code_closed`` ends it; ``code_answered`` says which texts a wake delivered.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from collections.abc import Callable
from typing import Any

from gateway import owner_reach

logger = logging.getLogger(__name__)

FIRST_CODE = 11  # Q1 to Q4 are quarters of a year in his other texts


def next_code(rows: list[dict]) -> str:
    return f"Q{max([FIRST_CODE - 1, *(int(r['code'][1:]) for r in rows if r.get('code'))]) + 1}"


def origin_of(source: Any, profile: str) -> dict:
    """The chat of *source* in the words of the ``wake`` verb (``control_address``)."""
    opens_thread = source.prospective_thread_id and not source.thread_id and source.chat_type != "dm"  # as build_session_key
    origin = {"platform": source.platform.value, "chat_type": "thread" if opens_thread else source.chat_type, "chat_id": source.chat_id,
              "thread_id": source.thread_id or source.prospective_thread_id, "user_id": source.user_id,
              "user_id_alt": source.user_id_alt, "scope_id": source.scope_id, "profile": source.profile or profile}
    return {name: str(value) for name, value in origin.items() if value}


def _quoted(texts: list[dict]) -> str:
    return "\n".join(f"{t['words']}\n[the owner's text message, word for word; ref {t['ref']}"
                     f"{'; ' + t['note'] if t.get('note') else ''}]" for t in texts)


def _wake_text(code: str, question: str, texts: list[dict]) -> str:
    return (f"The owner answered {code} by text. You no longer wait for that question, so nothing else has his answer: "
            f"read his words and act on them as on a message of his in this chat.\n\nYou asked: {question}\n\n"
            f"{_quoted(texts)}")


async def accept(runner: Any, params: dict) -> dict:
    """``params``: code, and texts: [{ref, words, note, live}], oldest first. ``live`` False: a text that only a wake may
    carry, because its sender is not proven. Answers as ``wake`` does, plus ``closed``."""
    reach, code = owner_reach._active, str(params["code"])
    if reach is None:
        return {"delivered": False, "error": "owner reach is off"}
    rows = [r for r in await asyncio.to_thread(owner_reach._rows, reach.ledger) if r.get("code") == code]
    asked = next((r for r in reversed(rows) if r["event"] == "would_text"), None)
    had = {ref for r in rows for ref in r.get("refs", ())}
    texts = [t for t in params["texts"] if t["ref"] not in had]
    if not texts:
        return {"delivered": True, "error": ""}
    if asked is None or any(r["event"] == "code_closed" for r in rows):
        return {"delivered": False, "closed": True, "error": f"{code} is closed"}
    await reach.stop_timers(code)
    refs = [t["ref"] for t in texts]
    if all(t.get("live", True) for t in texts) and await asyncio.to_thread(reach.answer_live, code, _quoted(texts), refs):
        logger.info("owner reach: %s answered by text %s", code, ", ".join(refs))
        return {"delivered": True, "error": ""}
    result = await runner._deliver_control_wake(
        {**asked["origin"], "text": _wake_text(code, asked["question"], texts), "human_owner": True, "wake_name": "owner-text"})
    if result.get("delivered") and not result.get("diverted"):
        await reach._log("code_answered", asked["id"], code=code, refs=refs)
    return result


def verb(runner: Any, loop: asyncio.AbstractEventLoop) -> Callable[[dict], dict]:
    """The handler; it runs on the socket's executor."""
    def handler(params: dict) -> dict:
        from gateway.control_socket import WAKE_SERVER_TIMEOUT
        future = asyncio.run_coroutine_threadsafe(accept(runner, params), loop)
        try:
            return future.result(timeout=WAKE_SERVER_TIMEOUT)
        except concurrent.futures.TimeoutError:
            future.cancel()
            return {"delivered": False, "error": f"not delivered within {WAKE_SERVER_TIMEOUT:.0f} s"}
    return handler
