"""A person's mid-reply request to change model, reasoning effort or speed runs as its own turn.

Owner ruling 2026-12-15 (Discord 1582609533413625928, card t_7ee57106, design cut of #1039): such a
message is never steered, redirected, interrupted, batched or merged. ``admit`` is the ONE admission
point; both busy entry points call it first (``run_inbound._hm_handle_running_session_message`` and
``run_busy._handle_active_session_busy_message``). An admitted EVENT goes on a per-session follow-up
list (``ConversationState.settings_followups``, cap 4), gets one acknowledgement, and the handler
returns. ``take`` is called at the turn-end drain (``run_turn._run_agent_drain_pending``): each
follow-up runs as its own turn, built from its own event, under its own sender, and the turn's
persisted user message (what ``session_model``'s opener-consent check reads) is the event's raw
authored text. Anything not admitted (no match, a full list, a classifier error) takes main's path
untouched.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

CAP = 4
ATTR = "_settings_followup"   # set on an admitted event; read by the drain's persisted-text step

# A change verb. "turn" counts only with on/off after the setting ("turn fast mode on").
_VERB = r"(?:switch(?:ing)?|use|set|change|go|enable|disable|back\s+to|turn\s+(?:on|off))"
# Setting nouns: always a setting word.
_NOUNS = r"(?:model|effort|reasoning|thinking|speed|fast\s+mode|priority\s+mode|speed\s+tier|service\s+tier)"
# Tier and effort words that are ordinary English elsewhere ("the fast path", "set a high bar"):
# a setting word only at the end of a clause or right before a setting noun / on / off.
_TIER = r"(?:ultra[- ]?fast|fast|priority|normal|standard|xhigh|x-high|extra[- ]high)"
_TIER_END = r"(?=\s*(?:[.!,;:?)]|$|(?:mode|speed|tier|effort|reasoning|on|off)\b))"
_SLASH = re.compile(r"^\s*/(?:model|reasoning|fast)\b", re.I)
# A clause that asks about the current state is not a request ("did you switch to opus?").
_QUESTION_START = re.compile(r"^\s*(?:how|what|which|why|when|where|who|did|does|do|is|are|was|were|has|have)\b",
                             re.I)
# Catalog names that are ordinary English words: never a model mention on their own.
_COMMON_WORDS = {"step", "trinity", "claude"}
_GAP = r"(?:\s+\S+){0,4}?\s+"   # up to four words between the verb and the setting word


def _catalog_names() -> Iterable[str]:
    """Model aliases, configured direct aliases and slot names. A failed lookup raises; ``admit``
    logs it and the message takes main's path."""
    from hermes_cli.model_registry import slot_view
    from hermes_cli.model_switch import MODEL_ALIASES, _load_direct_aliases
    names: List[str] = list(MODEL_ALIASES) + list(_load_direct_aliases()[0]) + list(slot_view())
    return [n for n in names if isinstance(n, str) and len(n.strip()) >= 3
            and n.strip().lower() not in _COMMON_WORDS]


def _setting_pattern() -> str:
    names = sorted({n.strip().lower() for n in _catalog_names()}, key=len, reverse=True)
    models = "|".join(re.escape(n) for n in names) or r"(?!)"
    return (rf"(?:{_NOUNS}\b|(?:{models})(?![\w-])|{_TIER}{_TIER_END})")


def is_settings_request(text: str) -> bool:
    """True when ``text`` asks to change model, effort or speed: a change verb followed (within four
    words, same clause) by a setting word, ``turn <setting> on|off``, or a slash form. NARROW on
    purpose: a bare mention ("that model is wrong") or a question about state ("how fast did the
    build finish?") is not one, and a miss only means main's handling."""
    if not isinstance(text, str) or not text.strip():
        return False
    if _SLASH.match(text):
        return True
    setting = _setting_pattern()
    request = re.compile(rf"(?<![\w-]){_VERB}{_GAP}(?:to\s+)?{setting}"
                         rf"|(?<![\w-])turn{_GAP}{setting}\s*(?:mode\s+)?(?:on|off)\b", re.I)
    for clause in re.findall(r"[^.!?;\n]+", text):
        if _QUESTION_START.match(clause):
            continue
        if request.search(clause.strip()):
            return True
    return False


def _eligible(runner: Any, event: Any) -> bool:
    """A person's plain text: no attachment, media, voice or caption, not a bot, not a self-injected
    event, not a slash command (main's deferred-settings line owns those), not a structured prompt
    reply, and not while the gateway drains for a restart."""
    from gateway.platforms.event import MessageType
    source = getattr(event, "source", None)
    return bool(
        getattr(event, "message_type", None) == MessageType.TEXT
        and not getattr(event, "media_urls", None) and not getattr(event, "media_types", None)
        and not getattr(event, "internal", False) and getattr(event, "wake_kind", None) is None
        and getattr(event, "allow_gateway_control", True) is True
        and getattr(event, "prompt_response", None) is None
        and source is not None and not getattr(source, "is_bot", False)
        and not event.get_command()
        and getattr(runner, "_draining", False) is False
        and isinstance(getattr(event, "text", None), str) and event.text.strip())


def admit(runner: Any, event: Any, session_key: str) -> Tuple[bool, Optional[str]]:
    """``(admitted, ack)``. Admitted: the event is on the session's follow-up list and ``ack`` is the
    one acknowledgement to send (None when this event was already admitted once and is coming back
    through the busy path, so it is not acknowledged twice). Not admitted: ``(False, None)`` and the
    caller runs main's code; nothing was written and nothing is sent."""
    if not session_key or not _eligible(runner, event):
        return False, None
    try:
        matched = is_settings_request(event.text)
    except Exception:
        logger.warning("settings_followup: classifier failed for session %s msg_id=%s; main's path",
                       session_key, getattr(event, "message_id", None), exc_info=True)
        return False, None
    if not matched:
        return False, None
    pending = runner._session_state(session_key).conversation.settings_followups
    if any(e is event for e in pending):
        return True, None
    if len(pending) >= CAP:
        logger.info("settings_followup: list full (%d) for session %s msg_id=%s; main's path",
                    CAP, session_key, getattr(event, "message_id", None))
        return False, None
    again = getattr(event, ATTR, False) is True
    pending.append(event)
    setattr(event, ATTR, True)
    event._gateway_accepted = True
    from gateway import inbox_log
    inbox_log.log_disposition("held", session_key, event, depth=len(pending), path="settings_followup")
    logger.info("settings_followup: admitted session=%s msg_id=%s sender=%s depth=%d", session_key,
                getattr(event, "message_id", None), getattr(event.source, "user_id", None), len(pending))
    if again:
        return True, None
    from agent.i18n import t
    return True, t("gateway.busy.queued_head") + t("gateway.busy.queued_tail")


def metadata(event: Any) -> dict:
    """Display metadata for the turn row: marks a settings follow-up, so the runner keeps its raw words
    as the persisted text even where it otherwise persists the prepared text (an interrupted history)."""
    return {"settings_followup": True} if getattr(event, ATTR, False) is True else {}


def take(runner: Any, session_key: Optional[str]) -> Optional[Any]:
    """Pop the FIRST admitted follow-up (first in, first out), or None."""
    if not session_key:
        return None
    state = runner._peek_session_state(session_key)
    pending = getattr(getattr(state, "conversation", None), "settings_followups", None)
    if not pending:
        return None
    return pending.pop(0)


def drop(runner: Any, session_key: Optional[str], why: str) -> int:
    """Clear the session's list (/stop, /new, reset) and log every event dropped. Never raises."""
    try:
        state = runner._peek_session_state(session_key) if session_key else None
        pending = getattr(getattr(state, "conversation", None), "settings_followups", None)
        if not pending:
            return 0
        dropped = list(pending)
        del pending[:]
        logger.info("settings_followup: dropped %d on %s for session %s msg_ids=%s", len(dropped), why,
                    session_key, [getattr(e, "message_id", None) for e in dropped])
        return len(dropped)
    except Exception:
        logger.warning("settings_followup: drop failed for session %s (%s)", session_key, why, exc_info=True)
        return 0
