"""The frame of a gateway notice in a running turn: the owner's answer to an inbox ask (``gateway.owner_inbox_steer``).

A script wrote it, and any local process can send one. So it never uses the steer marker, which speaks as the user;
``prompt_builder.STEER_CHANNEL_NOTE`` tells the model that this one carries no user authority by itself.
"""

from __future__ import annotations

import logging
from typing import Any

from agent.message_metadata import tag_turn_row
from session_rules.display_kinds import GATEWAY_NOTICE_DISPLAY_KIND

logger = logging.getLogger(__name__)

GATEWAY_NOTICE_OPEN = (
    "[GATEWAY NOTICE, delivered once at this position and not again when replayed from conversation history; "
    "written by the approvals script, not typed by the user]"
)
GATEWAY_NOTICE_CLOSE = "[/GATEWAY NOTICE]"


def gateway_notice_row(texts: list[str]) -> dict[str, Any]:
    """The standalone ``role:user`` row that carries gateway notices, each in its own frame. Its origin and kind
    are not a person's, so compaction, memory and consent never read it as the user's words."""
    content = "\n\n".join(f"{GATEWAY_NOTICE_OPEN}\n{text}\n{GATEWAY_NOTICE_CLOSE}" for text in texts)
    return {"role": "user", "content": content, "origin": "wake", "display_kind": GATEWAY_NOTICE_DISPLAY_KIND}


def insert_gateway_notice(agent: Any, messages: list, at: int) -> bool:
    """At an injection site, after its commits: put the notices they handed over (``add_gateway_notice``) in as one
    row at *at*. False without one."""
    texts = getattr(agent, "__dict__", {}).pop("_gateway_notices", None)
    if not texts:
        return False
    messages.insert(at, tag_turn_row(gateway_notice_row(texts)))
    logger.info("Delivered %d gateway notice(s) to the running turn", len(texts))
    return True
