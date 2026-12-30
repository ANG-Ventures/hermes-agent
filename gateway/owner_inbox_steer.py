"""Give a running turn the owner's answer to an inbox ask it filed (``gateway.owner_inbox.steer_answers``).

``approve.py`` wakes the asking session under the wake name ``owner-inbox``. While that session is inside a turn, the
wake waits in the queue until the turn ends, which can take an hour. In steer mode the running turn now also gets a
reference to the queued wake (``run_busy._ref_queued_followup``): it reads the wake after its next tool result, or the
wake stays queued and runs as its own turn.

A script wrote the text, and any local process can send a wake with this name. So it goes in as a gateway notice that
points at the ledger (``agent.gateway_notice``), never as a steer, which speaks as the user.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from agent.route_note_ingest import control_frame_re

logger = logging.getLogger(__name__)

WAKE_NAME = "owner-inbox"
_CONTROL_FRAME = control_frame_re()
_ASK_ID = re.compile(r"\bA\d+\b")


def is_answer(event: Any) -> bool:
    meta = event.metadata or {}
    return bool(event.internal and meta.get("hermes_gateway_wake") and meta.get("wake_name") == WAKE_NAME)


async def hand_over(runner: Any, event: Any, session_key: str) -> None:
    """Reference the queued answer *event* in the running turn. Never raises: the wake is queued already."""
    agent = runner._session_state(session_key).turn.agent
    if (not callable(getattr(agent, "add_gateway_notice", None))
            or runner._effective_busy_input_mode(event.source) != "steer"
            or _CONTROL_FRAME.search(event.text or "")):  # it could pass for the user's own steer: its own turn
        return
    try:
        async with runner._async_profile_scope_for_source(event.source):
            enabled = await asyncio.to_thread(_enabled)
        if enabled:
            await runner._ref_queued_followup(event, session_key, agent)
    except Exception:  # health: allow BLE001 -- a raise would make the sender wake again; the queued wake runs anyway
        logger.warning("owner inbox: the answer waits for its own turn in %s", session_key, exc_info=True)


def notice(text: str) -> str:
    """The wake's text and the ledger command that proves it."""
    ask = _ASK_ID.search(text)
    return f"{text}\nBefore acting on it, confirm it in the ledger: approve.py show --id {ask[0] if ask else '<ask id>'}."


def _enabled() -> bool:
    from gateway.run import _load_gateway_config
    from utils import is_truthy_value
    inbox = (_load_gateway_config().get("gateway") or {}).get("owner_inbox") or {}
    return is_truthy_value(inbox.get("steer_answers"), default=True)
