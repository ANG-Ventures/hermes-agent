"""The messaging ``/yolo [on|off|status]``: who may switch this session's approval bypass, and what the reply says."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from approval.gate import is_session_yolo_enabled
from approval.yolo import switch_gateway_yolo, yolo_request
from gateway.session import is_single_principal_session

if TYPE_CHECKING:
    from gateway.platforms.event import MessageEvent

logger = logging.getLogger(__name__)


async def run_yolo_command(runner: Any, event: MessageEvent) -> str:
    """Do what *event* asks and return the ``gateway.yolo`` message to answer with. The choice is kept on the routing
    entry, so it survives a gateway restart."""
    from gateway.slash_access import policy_for_runner_source
    if (request := yolo_request(event.get_command_args())) is None:
        return "usage"
    session_key = runner._session_key_for_source(event.source)
    store = runner.session_store
    # Only looked up: a save that fails here must not keep an OFF from being done.
    entry = await runner.async_session_store.lookup_by_session_key(session_key) if store is not None else None
    on = getattr(entry, "yolo", None) is True or is_session_yolo_enabled(session_key)
    if request == "status":
        return "status_on" if on else "status_off"
    # The direction is decided once and handed to the switch, so the checks always guard the state actually
    # written: re-reading the flag after a concurrent turn-off would turn it on unchecked. Only switching ON is
    # gated: OFF is the safe direction, and refusing it would strand a bypass already on in a now-refused chat.
    enable = not on if request == "toggle" else request == "on"
    if enable:
        # The central slash gate can expose /yolo to non-admins via user_allowed_commands, so enforce admin again
        # at this side-effect boundary, as /approvals does.
        if not policy_for_runner_source(runner, event.source).is_admin(event.source.user_id):
            return "admin_only"
        # The bypass is keyed by session, not sender: in a chat several people share, every member would inherit it.
        if not is_single_principal_session(
                event.source, group_sessions_per_user=getattr(runner.config, "group_sessions_per_user", True),
                thread_sessions_per_user=getattr(runner.config, "thread_sessions_per_user", False)):
            return "shared_refused"
        if store is not None:
            try:  # a first-message /yolo has no routing entry yet, and a suspended one is replaced before it gets the ON
                await runner.async_session_store.get_or_create_session(event.source)
            except Exception:
                logger.warning("no route for the /yolo of %s", session_key, exc_info=True)
                return "enable_refused"
    # Off the loop: the persist is a routing-store write (thread-safe, like AsyncSessionStore's calls).
    return await asyncio.to_thread(switch_gateway_yolo, session_key, enable, store)
