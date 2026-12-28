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
from utils import is_truthy_value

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


def _has_model_choice(runner: Any, session_key: str, source: Any) -> bool:
    """Whether the chat has a model of its own: a ``/model`` choice (or one that cannot be read), or its channel's
    override. The session process runs the profile's model, so such a turn is refused rather than answered by
    another model than the one chosen."""
    from gateway.run_turn_prepare import _channel_override
    if runner._session_model_override(session_key):
        return True
    channel = _channel_override(runner, source)
    if channel is not None and (channel.model or channel.provider):
        return True
    return runner._persisted_session_route_identity(session_key).state != "absent"


def _terminal_backend(config: Any) -> str:
    """The backend this profile's shell runs on in the gateway: ``local``, or the first other answer of the two the
    terminal tool can get. The config's own ``terminal.backend`` (``env_type`` in an old config) comes first, since
    a gateway that never bound a policy may not have carried it into its environment; then the ``TERMINAL_ENV`` the
    tool reads: the bound policy of a gateway that serves several profiles (the profile's `.env`, the launch
    environment, its config, the managed config), else the process's. A policy that cannot be read is not local."""
    from terminal_backends.terminal_scope import TerminalPolicyUnavailable, terminal_env
    from hermes_cli.terminal_env import normalize_terminal_mapping
    try:
        named = [terminal_env("TERMINAL_ENV", "local")]
    except TerminalPolicyUnavailable:
        return "one that cannot be read"
    terminal = normalize_terminal_mapping(config.get("terminal"))
    if terminal.get("backend") is not None:
        named.insert(0, terminal["backend"])
    backends = [str(name).strip().lower() for name in named]
    return next((backend for backend in backends if backend != "local"), "local")


def _refusal(config: Any) -> str:
    """Why no chat of this profile can run on a pool computer, or "". The session process runs the profile's shell
    as the pool login on the local terminal, behind the pool host's gate and no other hook
    (``kanban_loop_stub.derive_config``): a profile that sandboxes its terminal or gates it with hooks of its own
    would run without either."""
    if not is_truthy_value((config.get("compression") or {}).get("in_place"), default=True):
        return ("This profile has `compression.in_place: false`: a compaction would give the chat a new session id, "
                "which the lease on the pool computer does not cover. Nothing ran. `/host clear` runs the chat here.")
    backend = _terminal_backend(config)
    if backend != "local":
        named = f"`{backend}`" if backend != "one that cannot be read" else backend
        return (f"This profile's terminal backend is {named}, not `local`, and a chat on a pool computer runs its "
                "commands there as the pool's login, outside that sandbox. Nothing ran. `/host clear` runs the chat "
                "here.")
    if config.get("hooks"):
        return ("This profile has `hooks` of its own, and a chat on a pool computer runs behind the pool computer's "
                "gate only. Nothing ran. `/host clear` runs the chat here.")
    return ""


def _refused(runner: Any, line: str) -> dict[str, Any]:
    """A turn refused before anything ran: the chat gets *line*, and the admission is recorded as failed, not as a
    completed turn whose output is the refusal."""
    from gateway.session_results import record_unexecuted_failure
    return runner._proxy_error_result(record_unexecuted_failure(line))


async def _on_pinned_host(runner: Any, *, message: Any, context_prompt: str, channel_prompt: Optional[str], source: Any,
                          session_id: str, session_key: Optional[str], run_generation: Optional[int],
                          has_history: bool) -> Optional[dict[str, Any]]:
    from gateway.run import _load_gateway_config
    from hermes_constants import get_hermes_home, profile_name_for_home
    config, home = _load_gateway_config(), get_hermes_home()
    store = getattr(runner, "session_store", None)
    on = host_pin.sessions_mode(config) == host_pin.FABRIC
    # Off, a profile that placed a chat once still tells ``run`` of the turn: it runs here, in no copy.
    if not session_key or store is None or not (on or host_pin.placed_once(home)):
        return None
    from agent.secret_scope import get_secret_str
    from fabric.session.stub import HostUnavailable
    from gateway.config import platform_value
    from gateway.run_config_loaders import ephemeral_prompt_for_turn
    # The holder gives a chat to one session. A forum topic and each user of a group are sessions of their own in
    # one chat id, so the session key is the chat's scope here.
    chat = {"scope_id": session_key, "chat_id": str(source.chat_id)} if source.chat_id else None
    still_current = runner._run_still_current_fn(session_key, run_generation)
    try:
        pinned = on and await asyncio.to_thread(lambda: host_pin.resolve(store, session_key, config).host)
        if pinned:      # before any refusal: a message that is refused before it ran is not history
            has_history = await asyncio.to_thread(session_hosts(runner).gateway_only, home, session_id, has_history)
        if pinned and _refusal(config):
            return _refused(runner, _refusal(config))
        if pinned and _has_model_choice(runner, session_key, source):
            return _refused(
                runner, "This chat has a model of its own (a `/model` choice or its channel's override), and a chat on a pool "
                "computer runs the profile's model. Nothing ran. Clear the model choice, or `/host clear` to run here.")
        result = await session_hosts(runner).run(
            config, store, session_key, home=home, profile=profile_name_for_home(home) or "default",
            session_id=session_id, message=message,
            context_prompt=ephemeral_prompt_for_turn(runner, source, context_prompt, channel_prompt) if pinned else "",
            platform=platform_value(getattr(source.platform, "value", source.platform)), chat=chat,
            token=get_secret_str(TOKEN_NAME), cancelled=lambda: not still_current(), has_history=has_history,
            pin=pinned or "")     # the pin the checks above saw: one set since then waits for the next turn
    except (host_pin.PinnedHostUnavailable, HostUnavailable) as unavailable:
        return _refused(runner, str(unavailable))
    except host_pin.PinWaitCancelled:
        return {"final_response": "", "messages": [], "api_calls": 0, "tools": [], "interrupted": True}
    if result is None:
        return None
    reply = result["final_response"]
    if not reply and result.get("stopped"):
        # The lease ended the turn, not the user: said, and never recorded as an empty answer.
        return {**runner._proxy_error_result(
            f"The turn on {result['host']} was stopped before it answered: {result['stopped']}. Tools may already "
            "have run. Send the message again; `/host` shows where this chat runs."),
            "failed": True, "completed": False, "error": f"stopped: {result['stopped']}"}
    if not reply and result.get("interrupted"):     # the user's stop: nothing to say, and no empty reply to record
        return {"final_response": "", "messages": [], "api_calls": result.get("api_calls") or 0, "tools": [],
                "interrupted": True}
    if not reply:
        logger.warning("fabric turn on %s gave no reply: %s", result["host"], result.get("error") or result.get("frame"))
        why = f" ({result['error']})" if result.get("error") else ""
        return {**runner._proxy_error_result(
            f"The turn on {result['host']} gave no reply{why}. Tools may already have run there. `/host` shows where "
            "this chat runs."),
            "failed": True, "completed": False, "error": result.get("error") or "no reply"}
    if result.get("left_silent"):
        reply = (f"({result['left_silent']} did not answer when this chat left it: its last messages may be missing "
                 f"from what {result['host']} read.)\n\n" + reply)
    if result.get("owed_line"):
        reply = f"{result['owed_line']}\n\n{reply}"
    # The conversation's rows are on the host and in the central copy; these two are this gateway's own record. What
    # the far agent said of the turn (failed, not completed) stays with it: a failure's text is not a normal answer,
    # and a turn the provider refused is not written here as a message the model is sent again.
    return {"final_response": reply, "messages": [{"role": "user", "content": message},
                                                  {"role": "assistant", "content": reply}],
            "api_calls": result.get("api_calls") or 0, "tools": [], "history_offset": 0, "agent_persisted": False,
            "session_id": session_id, "response_previewed": False, "interrupted": bool(result.get("interrupted")),
            **{name: result[name] for name in ("failed", "completed", "error", "failure_reason") if result.get(name) is not None}}


def spoken(history: Any) -> bool:
    """Whether the gateway's transcript of a chat holds a message of the user or the model."""
    return any(row.get("role") in ("user", "assistant") for row in history or ())


async def run_off_host(runner: Any, *, history: list, event_message_id: Optional[str], scheduled_heartbeat: bool,
                       channel_prompt: Optional[str] = None, **turn: Any) -> Optional[dict[str, Any]]:
    """The turn's result when it ran on the pinned pool host or through the proxy; None when it runs here."""
    placed = await _on_pinned_host(runner, has_history=spoken(history), channel_prompt=channel_prompt, **turn)
    if placed is not None or not runner._get_proxy_url():
        return placed
    return await runner._run_agent_via_proxy(history=history, event_message_id=event_message_id,
                                             scheduled_heartbeat=scheduled_heartbeat, **turn)
