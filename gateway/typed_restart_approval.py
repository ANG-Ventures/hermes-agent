"""What a typed ``/approve`` may do to a pending ``gateway_restart`` prompt: answer it once, and only it.

A platform can deliver one message twice, and a restart is what makes it likely: Telegram sends an update again when the
gateway exits before confirming it. So every ``/approve`` message that answers a prompt is written down first, in a file
that outlives the restart, and a message already in it approves no restart. It is recorded whatever it answered: a yes to
a command is not a yes to a restart. Card buttons carry their prompt's request id and never come through here.
"""

import asyncio
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Optional

from agent.i18n import t
from approval.gate import list_gateway_approval_authority
from utils import atomic_json_write

logger = logging.getLogger(__name__)

# /approve modifier tokens -> approval choice (default "once").
APPROVE_CHOICE_BY_ARG = {"once": "once", **dict.fromkeys(("always", "permanent", "permanently"), "always"),
                         **dict.fromkeys(("session", "ses"), "session")}

_KEEP_S = 7 * 24 * 3600  # Telegram, the platform that redelivers across a restart, keeps an update for 24 hours
_LOCK = threading.Lock()


def _read(path: Path) -> dict[str, dict[str, Any]]:
    """The recorded uses. A read the disk refuses raises: an unread use must not pass for no use."""
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, ValueError):
        return {}


def _first_use(path: Path, message: str, answered: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Record that *message* answers the prompts in *answered*. Returns its earlier use instead, if it has one."""
    with _LOCK:
        now = time.time()
        used = {key: use for key, use in _read(path).items() if now - use["at"] < _KEEP_S}
        if message in used:
            return used[message]
        atomic_json_write(path, {**used, message: {**answered, "at": now}}, mode=0o600)
        return None


async def refusal(runner: Any, event: Any, session_key: str, request_ids: list[str], args: list[str]) -> Optional[str]:
    """Why this ``/approve`` may not settle *request_ids*, or None once its message is recorded as used."""
    from gateway.run import _hermes_home  # health: allow PLC0415 -- gateway.run imports the slash handlers

    restart = any(entry.get("identified_only") and entry["request_id"] in request_ids
                  for entry in list_gateway_approval_authority(session_key))
    if restart and any(arg != "all" and arg not in APPROVE_CHOICE_BY_ARG and arg not in request_ids for arg in args):
        return t("gateway.approve.restart_other_target")
    if not event.message_id:
        return None  # a native slash command: the platform gives it no message to deliver again
    answered = {"requests": request_ids, "generation": runner._current_session_run_generation(session_key)}
    try:
        earlier = await asyncio.to_thread(_first_use, _hermes_home / "gateway" / "used_approvals.json",
                                          f"{session_key}#{event.message_id}", answered)
    except OSError:
        logger.warning("Could not record the use of an /approve message", exc_info=True)
        return t("gateway.approve.restart_unrecorded") if restart else None
    if earlier is None or not restart:
        return None
    logger.warning("PHASE=gateway_restart_replay_refused session=%s message=%s first=%s now=%s",
                   session_key, event.message_id, earlier, answered)
    return t("gateway.approve.restart_already_used")
