"""What a typed ``/approve`` may do to a pending ``gateway_restart`` prompt: answer it once, and only it.

A platform can deliver one message twice, and a restart is what makes it likely: Telegram sends an update again when the
gateway exits before confirming it. So every ``/approve`` message that answers a prompt is written down first, in a file
that outlives the restart, and a message already in it approves no restart. It is recorded whatever it answered: a yes to
a command is not a yes to a restart. Card buttons carry their prompt's request id and never come through here.

A slash command has no message. On the gateway's own Discord connection its event has no id and is not recorded, because
it cannot come twice: Discord sends an interaction once per gateway session, discord.py resumes a session after the last
event it received and only inside one process, and the adapter's history sweeps take typed messages only. A Discord
holder does give an unacknowledged command again, so it names each by its interaction id, which is recorded here.
Slack's slash commands and the messages of Signal and SimpleX have no message id either; their adapters name each by
its ``delivery_id``.
"""

import asyncio
import json
import logging
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Optional

from agent.i18n import t
from approval.gate import list_gateway_approval_authority
from gateway.session_identity import identity_of
from utils import atomic_json_write

logger = logging.getLogger(__name__)

# /approve modifier tokens -> approval choice (default "once").
APPROVE_CHOICE_BY_ARG = {"once": "once", **dict.fromkeys(("always", "permanent", "permanently"), "always"),
                         **dict.fromkeys(("session", "ses"), "session")}

_KEEP_S = 7 * 24 * 3600  # Telegram, the platform that redelivers across a restart, keeps an update for 24 hours
_LOCK = threading.Lock()


def _read(path: Path) -> dict[str, dict[str, Any]]:
    """The recorded uses. An unreadable or damaged file raises: an unread use must not pass for no use."""
    try:
        used = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    if not isinstance(used, dict) or not all(
            isinstance(use, dict) and type(use.get("at")) in (int, float) and 0 <= use["at"] <= sys.float_info.max
            for use in used.values()):
        raise ValueError(f"{path} is JSON, but not a record of uses")
    return used


def _first_use(path: Path, message: str, answered: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Record that *message* answers the prompts in *answered*. Returns its earlier use instead, if it has one."""
    with _LOCK:
        now = time.time()
        used = {key: use for key, use in _read(path).items() if now - use["at"] < _KEEP_S}
        if message in used:
            return used[message]
        atomic_json_write(path, {**used, message: {**answered, "at": now}}, mode=0o600)
        return None


def _restart_ids(session_key: str) -> list[str]:
    return [entry["request_id"] for entry in list_gateway_approval_authority(session_key) if entry.get("identified_only")]


def named_restart(session_key: str, args: Sequence[str]) -> Optional[str]:
    """The pending restart request *args* name, so ``/approve <its id>`` settles it and not an older command."""
    return next((rid for rid in _restart_ids(session_key) if rid in args), None)


def _message_key(event: Any, message: str) -> str:
    """The message as the platform numbers it, per receiving bot and chat. Never the session: a redelivered message
    can be routed to another one (a topic-mode DM goes to the newest topic)."""
    source, identity = event.source, identity_of(event.source)
    bot = identity.transport_profile if identity is not None else source.profile
    return json.dumps([source.platform.value, bot, source.chat_id, message])


async def refusal(runner: Any, event: Any, session_key: str, request_ids: list[str], args: list[str]) -> Optional[str]:
    """Why this ``/approve`` may not settle *request_ids*, or None once its message is recorded as used."""
    from gateway.run import _hermes_home  # health: allow PLC0415 -- gateway.run imports the slash handlers

    restart = [rid for rid in _restart_ids(session_key) if rid in request_ids]
    if restart and any(arg != "all" and arg not in APPROVE_CHOICE_BY_ARG and arg not in restart for arg in args):
        return t("gateway.approve.restart_other_target")
    message = event.message_id or event.delivery_id
    if not message:
        return None  # not recorded: see the module docstring
    answered = {"session": session_key, "requests": request_ids,
                "generation": runner._current_session_run_generation(session_key)}
    path = _hermes_home / "gateway" / "used_approvals.json"
    try:
        earlier = await asyncio.to_thread(_first_use, path, _message_key(event, message), answered)
    except (OSError, ValueError):
        logger.warning("Could not record the use of an /approve message in %s", path, exc_info=True)
        return t("gateway.approve.restart_unrecorded") if restart else None
    if earlier is None or not restart:
        return None
    logger.warning("PHASE=gateway_restart_replay_refused message=%s first=%s now=%s", message, earlier, answered)
    return t("gateway.approve.restart_already_used")
