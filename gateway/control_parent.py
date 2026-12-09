"""Control parent of a session: whose wakes go to the front of its queue (t_e47ee113).

A session that hands its results up to another session (an orchestrator thread reporting to the main
chat) names that session as its CONTROL PARENT. A control-socket wake whose sender is that parent is a
CONTROL wake: it queues where a person's message goes, ahead of the machine wakes (kanban, boomerang,
detached-run, delegation), and the queue cap never refuses it (``queue_mgmt.is_person_item``,
``run_busy._queue_or_replace_pending_event``). Measured case: on 2026-12-07 main's rulings reached the
busy orchestrator 3 h 12 min and 3.4 h late, behind 235 machine wakes, and the cap refused 10 wakes.

The link is recorded by the CHILD, never claimed by the sender: a control-socket wake that carries
``sender_session_key`` (or ``sender_session_id``) and ``hand_up: true`` stores, on the SENDER's own
session entry, the woken session as its control parent. A wake from any other session is an ordinary
machine wake, so a session cannot make itself another session's parent.

The sender names itself, by design: the control socket is mode 0600 and every session on it is the
owner's, so this lane is a priority order among the owner's own sessions, not an authentication boundary.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

#: SessionEntry.metadata key: the session_key of this session's control parent.
CONTROL_PARENT_KEY = "control_parent_session_key"


def sender_session_key(store: Any, params: dict) -> str:
    """The sending session's key from the wake params: ``sender_session_key`` as given, else the key of
    the live entry for ``sender_session_id``; '' when neither names a session, and '' when both are
    given and name different sessions (F45: the wake is then an ordinary machine wake)."""
    key = str(params.get("sender_session_key") or "").strip()
    sid = str(params.get("sender_session_id") or "").strip()
    if key and not sid:
        return key
    if not sid or store is None:
        return ""
    try:
        entry = store.lookup_by_session_id(sid)
    except Exception:
        logger.debug("control parent: sender session id lookup failed", exc_info=True)
        return ""
    found = str(getattr(entry, "session_key", "") or "")
    if key and found != key:
        logger.info("control parent: sender key %s and session id %s name different sessions; ordinary wake",
                    key, sid)
        return ""
    return found


def record_hand_up(store: Any, sender_key: str, target_key: str) -> bool:
    """Store *target_key* as the control parent of the sender's own session. True when stored."""
    if store is None or not sender_key or not target_key or sender_key == target_key:
        return False
    try:
        if store.lookup_by_session_key(sender_key) is None:
            return False
        if store.get_session_metadata(sender_key, CONTROL_PARENT_KEY) == target_key:
            return True
        stored = bool(store.set_session_metadata(sender_key, CONTROL_PARENT_KEY, target_key))
    except Exception:
        logger.warning("control parent: could not record %s -> %s", sender_key, target_key, exc_info=True)
        return False
    if stored:
        logger.info("control parent: session %s hands up to %s (its control parent)", sender_key, target_key)
    return stored


def is_parent_wake(store: Any, sender_key: str, target_key: str) -> bool:
    """True when *sender_key* is the recorded control parent of *target_key*."""
    if store is None or not sender_key or not target_key or sender_key == target_key:
        return False
    try:
        parent: Optional[str] = store.get_session_metadata(target_key, CONTROL_PARENT_KEY)
    except Exception:
        logger.debug("control parent: metadata read failed for %s", target_key, exc_info=True)
        return False
    return bool(parent) and parent == sender_key
