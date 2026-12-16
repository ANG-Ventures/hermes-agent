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

# Closed vocabulary (operator ruling 2026-12-15 22:20 on #1041): a clause is a request only when
# EVERY word in it is a change verb, a value, a setting noun or a filler, and it has a change verb
# and a target. One word outside these lists anywhere in the message: not a request.
_VERBS = {"switch", "use", "set", "change", "go", "enable", "disable", "turn"}
_TIERS = {"fast", "ultrafast", "priority"}
_EFFORTS = {"minimal", "low", "medium", "high", "xhigh", "max"}
_NOUN_ONLY_VALUES = {"normal", "standard"}       # a value only with a setting noun in the clause
_NOUNS = {"model", "effort", "reasoning", "thinking", "speed", "mode", "tier", "level"}
_FILLERS = {"to", "the", "a", "back", "over", "into", "it", "me", "us", "my", "this", "chat", "session",
            "thread", "conversation", "for", "with", "at", "and", "on", "off", "now", "please", "can",
            "could", "you", "would", "ok", "okay", "hey", "also", "then", "lets", "let's", "just"}
_MAX_WORDS = 20
_SLASH = re.compile(r"^\s*/(?:model|reasoning|fast)\b", re.I)
# Catalog names that are ordinary English words: never a model value.
_COMMON_WORDS = {"step", "trinity", "claude"}
# A word keeps inner dots, dashes, slashes and colons (``work.v2``, ``gpt-6.2-sol``); a clause ends
# at , ; ! ? a newline, or a period followed by space or the end (not one inside a model name).
_WORD = re.compile(r"[\w][\w.\-'/:]*[\w]|[\w]")
_CLAUSE_SPLIT = re.compile(r"[,;!?\n]|\.(?=\s|$)")


def _catalog_names() -> Iterable[str]:
    """Model aliases, configured direct aliases and slot names, lowercased. A failed lookup raises;
    ``admit`` logs it and the message takes main's path."""
    from hermes_cli.model_registry import slot_view
    from hermes_cli.model_switch import MODEL_ALIASES, _load_direct_aliases
    names: List[str] = list(MODEL_ALIASES) + list(_load_direct_aliases()[0]) + list(slot_view())
    return {n.strip().lower() for n in names if isinstance(n, str) and len(n.strip()) >= 2
            and n.strip().lower() not in _COMMON_WORDS}


def _clause_is_request(words: List[str], models: set) -> bool:
    has_noun = any(w in _NOUNS for w in words)
    verb = any(w in _VERBS for w in words) or any(
        a == "back" and b == "to" for a, b in zip(words, words[1:]))
    if not verb:
        return False
    if any(w in models or w in _TIERS or w in _EFFORTS for w in words):
        return True
    if any(a == "extra" and b == "high" for a, b in zip(words, words[1:])):
        return True
    if has_noun and any(w in _NOUN_ONLY_VALUES for w in words):
        return True
    if "off" in words and any(w in ("reasoning", "thinking") for w in words):
        return True                                       # "set reasoning to off"
    # enable/disable/turn on/turn off with reasoning, thinking, fast mode or priority mode
    toggle = "enable" in words or "disable" in words or ("turn" in words and ("on" in words or "off" in words))
    return toggle and any(w in ("reasoning", "thinking") for w in words)


def is_settings_request(text: str) -> bool:
    """True when ``text`` asks to change model, effort or speed. NARROW on purpose: every word must
    come from the closed vocabulary above, a clause needs a change verb and a target, and a message
    over 20 words is never one. Slash forms count. A miss only means main's handling."""
    if not isinstance(text, str) or not text.strip():
        return False
    if _SLASH.match(text):
        return True
    lowered = text.lower()
    if len(_WORD.findall(lowered)) > _MAX_WORDS:
        return False
    models = _catalog_names()
    vocab = _VERBS | _TIERS | _EFFORTS | _NOUN_ONLY_VALUES | _NOUNS | _FILLERS | models | {"extra"}
    request = False
    for clause in _CLAUSE_SPLIT.split(lowered):
        words = _WORD.findall(clause)
        if not words:
            continue
        if any(w not in vocab for w in words):
            return False
        if any(w == "extra" for w in words) and not any(
                a == "extra" and b == "high" for a, b in zip(words, words[1:])):
            return False
        request = request or _clause_is_request(words, models)
    return request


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
    through the busy path, so it is not acknowledged twice, or when the ack text failed). Not
    admitted: ``(False, None)`` and the caller runs main's code; nothing was written and nothing is
    sent. Never raises: an error up to and including the append means not admitted; an error after
    the append is logged and the event stays admitted."""
    msg_id = getattr(event, "message_id", None)
    try:
        if not session_key or not _eligible(runner, event):
            return False, None
        if not is_settings_request(event.text):
            return False, None
        pending = runner._session_state(session_key).conversation.settings_followups
        if any(e is event for e in pending):
            return True, None
        if len(pending) >= CAP:
            logger.info("settings_followup: list full (%d) for session %s msg_id=%s; main's path",
                        CAP, session_key, msg_id)
            return False, None
        again = getattr(event, ATTR, False) is True
        pending.append(event)
    except Exception:
        try:
            logger.warning("settings_followup: admission failed for session %s msg_id=%s; main's path",
                           session_key, msg_id, exc_info=True)
        except Exception:
            pass
        return False, None
    # Admitted. Nothing below may raise: a failure is logged and the event stays admitted.
    try:
        setattr(event, ATTR, True)
        event._gateway_accepted = True
    except Exception:
        _log_after_admit("marking", session_key, msg_id)
    try:
        from gateway import inbox_log
        inbox_log.log_disposition("held", session_key, event, depth=len(pending), path="settings_followup")
    except Exception:
        _log_after_admit("inbox_log", session_key, msg_id)
    try:
        logger.info("settings_followup: admitted session=%s msg_id=%s sender=%s depth=%d", session_key,
                    msg_id, getattr(getattr(event, "source", None), "user_id", None), len(pending))
    except Exception:
        pass
    if again:
        return True, None
    try:
        from agent.i18n import t
        return True, t("gateway.busy.queued_head") + t("gateway.busy.queued_tail")
    except Exception:
        _log_after_admit("ack text", session_key, msg_id)
        return True, None


def _log_after_admit(what: str, session_key: str, msg_id: Any) -> None:
    try:
        logger.warning("settings_followup: %s failed after admitting session %s msg_id=%s; kept",
                       what, session_key, msg_id, exc_info=True)
    except Exception:
        pass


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
