"""Where a gateway turn runs when it does not run in this process.

``run_off_host`` is the one question ``_run_agent_inner`` asks before it builds a local agent: a conversation pinned
to a pool host under ``placement.sessions: fabric`` runs there (``fabric.session.stub``), a gateway with a proxy URL
forwards to it, and anything else answers None and runs here, as today.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from gateway import host_pin

logger = logging.getLogger(__name__)

#: The coordinator's bearer token, in the profile's ``.env``; unset sends none.
TOKEN_NAME = "FABRIC_COORDINATOR_TOKEN"


def session_hosts(runner: Any) -> Any:
    """The runner's ``fabric.session.stub.SessionHosts``, made at the first placed turn."""
    hosts = getattr(runner, "_fabric_session_hosts", None)
    if hosts is None:
        from fabric.session.stub import SessionHosts
        hosts = runner._fabric_session_hosts = SessionHosts(asyncio.get_running_loop())
    return hosts


def _has_model_choice(runner: Any, session_key: str) -> bool:
    """Whether the chat has a ``/model`` choice of its own (or one that cannot be read): the session process runs the
    profile's model, so such a turn is refused rather than answered by another model than the one chosen."""
    if runner._session_model_override(session_key):
        return True
    return runner._persisted_session_route_identity(session_key).state != "absent"


async def _on_pinned_host(runner: Any, *, message: Any, context_prompt: str, source: Any, session_id: str,
                          session_key: Optional[str], run_generation: Optional[int],
                          has_history: bool) -> Optional[dict[str, Any]]:
    from gateway.run import _load_gateway_config
    config = _load_gateway_config()
    store = getattr(runner, "session_store", None)
    if host_pin.sessions_mode(config) != host_pin.FABRIC or not session_key or store is None:
        return None
    from agent.secret_scope import get_secret_str
    from fabric.session.stub import HostUnavailable
    from gateway.config import platform_value
    from hermes_constants import get_hermes_home, profile_name_for_home
    home = get_hermes_home()
    # The holder gives a chat to one session. A forum topic and each user of a group are sessions of their own in
    # one chat id, so the session key is the chat's scope here.
    chat = {"scope_id": session_key, "chat_id": str(source.chat_id)} if source.chat_id else None
    still_current = runner._run_still_current_fn(session_key, run_generation)
    try:
        if (await asyncio.to_thread(lambda: host_pin.resolve(store, session_key, config).host)
                and _has_model_choice(runner, session_key)):
            return runner._proxy_error_result(
                "This chat has a `/model` choice, and a chat on a pool computer runs the profile's model. Nothing ran. "
                "Clear the model choice, or `/host clear` to run here.")
        result = await session_hosts(runner).run(
            config, store, session_key, home=home, profile=profile_name_for_home(home) or "default",
            session_id=session_id, message=message, context_prompt=context_prompt,
            platform=platform_value(getattr(source.platform, "value", source.platform)), chat=chat,
            token=get_secret_str(TOKEN_NAME), cancelled=lambda: not still_current(), has_history=has_history)
    except (host_pin.PinnedHostUnavailable, HostUnavailable) as unavailable:
        return runner._proxy_error_result(str(unavailable))
    except host_pin.PinWaitCancelled:
        return {"final_response": "", "messages": [], "api_calls": 0, "tools": [], "interrupted": True}
    if result is None:
        return None
    reply = result["final_response"]
    if not reply and not result.get("interrupted"):
        logger.warning("fabric turn on %s gave no reply: %s", result["host"], result.get("error") or result.get("frame"))
        why = f" ({result['error']})" if result.get("error") else ""
        return {**runner._proxy_error_result(
            f"The turn on {result['host']} gave no reply{why}. `/host` shows where this chat runs."),
            "failed": True, "completed": False, "error": result.get("error") or "no reply"}
    # The conversation's rows are on the host and in the central copy; these two are this gateway's own record. What
    # the far agent said of the turn (failed, not completed) stays with it: a failure's text is not a normal answer.
    return {"final_response": reply, "messages": [{"role": "user", "content": message},
                                                  {"role": "assistant", "content": reply}],
            "api_calls": result.get("api_calls") or 0, "tools": [], "history_offset": 0, "agent_persisted": False,
            "session_id": session_id, "response_previewed": False, "interrupted": bool(result.get("interrupted")),
            **{name: result[name] for name in ("failed", "completed", "error") if result.get(name) is not None}}


async def run_off_host(runner: Any, *, history: list, event_message_id: Optional[str], scheduled_heartbeat: bool,
                       **turn: Any) -> Optional[dict[str, Any]]:
    """The turn's result when it ran on the pinned pool host or through the proxy; None when it runs here."""
    spoken = any(row.get("role") in ("user", "assistant") for row in history or ())
    placed = await _on_pinned_host(runner, has_history=spoken, **turn)
    if placed is not None or not runner._get_proxy_url():
        return placed
    return await runner._run_agent_via_proxy(history=history, event_message_id=event_message_id,
                                             scheduled_heartbeat=scheduled_heartbeat, **turn)
