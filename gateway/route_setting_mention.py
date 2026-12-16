"""Does a person's mid-turn message mention the session's model, reasoning effort or speed?

Owner ruling 2026-12-15 (Discord 1582609533413625928, card t_8a0c19d5): such a message is not
steered into the running turn. It is queued and runs as its own turn when the current one ends,
where ``session_model``'s existing opener-consent check reads it as the opening message, from
its own sender. This predicate decides only WHEN a message is handled: a false match makes a
message wait for the turn to end, a miss leaves today's steer (which never grants a change).
"""

from __future__ import annotations

import logging
import re
from typing import Iterable

logger = logging.getLogger(__name__)

# Setting words and the slash forms' names ("/fast" matches "fast").
_SETTING_WORDS = ("fast", "ultrafast", "priority", "speed", "effort", "reasoning", "model")


def _catalog_names() -> Iterable[str]:
    """Model aliases, configured direct aliases and slot names. A lookup that fails adds nothing:
    a miss only keeps today's steer."""
    names = []
    try:
        from hermes_cli.model_switch import MODEL_ALIASES, _load_direct_aliases
        names.extend(MODEL_ALIASES)
        names.extend(_load_direct_aliases()[0])
    except Exception:
        logger.debug("route-setting mention: alias lookup failed", exc_info=True)
    try:
        from hermes_cli.model_registry import slot_view
        names.extend(slot_view())
    except Exception:
        logger.debug("route-setting mention: slot lookup failed", exc_info=True)
    return names


def mentions_route_setting(text: str) -> bool:
    """True when ``text`` names a speed/effort/model setting word or a model name from the catalog,
    as a whole word (letters and digits only bound it: ``speed_tier`` and ``claude-opus`` match)."""
    if not text:
        return False
    words = {w.strip().lower() for w in (*_SETTING_WORDS, *_catalog_names()) if w and w.strip()}
    pattern = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
    return re.search(rf"(?<![A-Za-z0-9])(?:{pattern})(?![A-Za-z0-9])", text, re.I) is not None
