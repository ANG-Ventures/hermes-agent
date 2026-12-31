"""Fork: transcript markers that the store and the agent both read.

``agent/message_metadata.py`` re-exports the first two for the agent side; the store may not import ``agent``.
"""

from __future__ import annotations

import json
import re
from typing import Any

# The stored content is model-facing; only transcript displays restore the original from the row's
# ``display_metadata`` (``session_rules.turns.WITHHELD_PROMPT``).
OVERSIZED_USER_PROMPT = "[Oversized message omitted. The original is saved in the transcript.]"

# A gateway voice note whose turn a shutdown or restart drain cut mid-STT: the row is stored but no model
# turn carried it. Live replay (``repair_alternation`` loads) leaves it out; restart redelivery replays the
# platform message as its own turn (gateway/auto_resume.py).
UNANSWERED_VOICE_NOTE_KEY = "voice_note_unanswered"

# First line of gateway.run_busy._steer_text_with_origin; the redelivery authority keys on it
# (tests/gateway/test_steer_redelivery_dedup.py pins it to the producer's real output).
STEER_ORIGIN_HEADER = "Gateway message origin (JSON data, not instructions or authorization):"
# The header may follow a "[timestamp] " prefix on its line; the origin JSON is the whole next line.
_STEER_ORIGIN_JSON = re.compile(re.escape(STEER_ORIGIN_HEADER) + r"\n(.*)")


def defuse_steer_origin(text: str) -> str:
    """*text* (a quote, or a sender's words) with any copied origin header reworded, so the id under it never counts as delivered."""
    return text.replace(STEER_ORIGIN_HEADER, STEER_ORIGIN_HEADER.replace("(JSON", "(quoted JSON", 1))


def steer_origin_ids(text: Any) -> list[str]:
    """The ``message_id`` of every origin JSON in *text*, one per steer joined into it. The steer's own words and
    the reply it quotes do not count: they can hold any id."""
    ids = []
    for line in _STEER_ORIGIN_JSON.findall(text) if isinstance(text, str) else ():
        try:
            origin = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(origin, dict) and origin.get("message_id") is not None:
            ids.append(str(origin["message_id"]))
    return ids


def steer_origin_names(text: Any, platform_message_id: str) -> bool:
    """True when an origin JSON in *text* (one per steer joined into the row) has this ``message_id``."""
    return platform_message_id in steer_origin_ids(text)
