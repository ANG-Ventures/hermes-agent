"""The messaging ``/yolo [on|off|status]``: who may switch this session's approval bypass, and what the reply says."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from approval.gate import is_session_yolo_enabled
from agent.i18n import t
from approval.yolo import off_status, switch_gateway_yolo, yolo_request
from gateway.session import is_single_principal_session
from gateway.session_authority import keyed_turn

if TYPE_CHECKING:
    from gateway.platforms.event import MessageEvent

logger = logging.getLogger(__name__)


async def run_yolo_command(runner: Any, event: MessageEvent) -> str:
    """Do what *event* asks and return the ``gateway.yolo`` message to answer with. The choice is kept on the routing
    entry, so it survives a gateway restart. One chat's run in the order they came: but an OFF never waits, and
    overtakes an ON that came before it (``switch_gateway_yolo``)."""
    if (request := yolo_request(event.get_command_args())) is None:
        return "usage"
    session_key = runner._session_key_for_source(event.source)
    if request == "off":
        return await _run(runner, event, request, session_key)
    async with keyed_turn(runner.__dict__.setdefault("_yolo_turns", {}), session_key):
        return await _run(runner, event, request, session_key)


async def unsaved_off_note(runner: Any, session_key: str) -> str:
    """What a reply to a /new must add: the chat's /yolo is off, but that could not be stored. Empty when it was."""
    store = getattr(runner, "session_store", None)
    if store is None or is_session_yolo_enabled(session_key):
        return ""
    try:
        status = await asyncio.to_thread(off_status, session_key, store)
    except Exception:
        logger.warning("could not tell whether the /yolo of %s is stored as off", session_key, exc_info=True)
        status = "disabled_unsaved"
    return "" if status == "status_off" else "\n\n" + t("gateway.yolo.disabled_unsaved")


async def _run(runner: Any, event: MessageEvent, request: str, session_key: str) -> str:
    from gateway.slash_access import policy_for_runner_source
    store = runner.session_store
    try:  # only looked up, but that may load the index and save a repair of it
        entry = await runner.async_session_store.lookup_by_session_key(session_key) if store is not None else None
    except Exception:
        if request != "off":
            raise
        logger.warning("no route looked up for the /yolo off of %s", session_key, exc_info=True)
        entry = None
    on = getattr(entry, "yolo", None) is True or is_session_yolo_enabled(session_key)
    if request == "status":
        return "status_on" if on else await _off_status(runner, event, session_key, entry)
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
    return await asyncio.to_thread(switch_gateway_yolo, session_key, enable, store, arrival=event.arrival)


async def _off_status(runner: Any, event: MessageEvent, session_key: str, entry: Any) -> str:
    store = runner.session_store
    status = await asyncio.to_thread(off_status, session_key, store)
    if status == "status_unread" and entry is None:
        # A chat without a route may get one that is ON, by a rename or a workspace's claim: as its next message would.
        try:
            entry = await runner.async_session_store.get_or_create_session(event.source)
        except Exception:
            logger.warning("no route for the /yolo status of %s", session_key, exc_info=True)
            return status
        status = "status_on" if entry.yolo is True else await asyncio.to_thread(off_status, session_key, store)
    return status
