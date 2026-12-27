"""``gateway_restart``: an agent asks for a restart of the gateway it runs in.

The terminal guard refuses a restart command typed inside the gateway (it would kill its own turn). This is the
call that refusal names. It asks the user through the ordinary approval prompt, every time and whatever
``approvals.mode`` says, and files a deferred request (``gateway/deferred_restart.py``) only on a yes. The
gateway restarts once the calling turn has ended and its reply is delivered; the session then resumes.
"""

import json
import logging
import os
import sys
import threading

from agent.delegation_context import is_delegated_child_context
from agent.turn_facade import detached_fork_origin
from approval import context, gate
from approval.prompt import request_elicitation_consent
from gateway import systemd_scope
from gateway.session_context import get_session_env
from tools.registry import registry, tool_error

logger = logging.getLogger(__name__)

_FILE_LOCK = threading.Lock()  # parallel calls in one turn file one request
_MAX_REASON_CHARS = 500


def _runner():
    ref = getattr(sys.modules.get("gateway.run"), "_gateway_runner_ref", None)
    return ref() if callable(ref) else None


def _nobody_to_ask(runner, session_key: str) -> str | None:
    """Why no person can be asked from this call, or None."""
    if is_delegated_child_context() or detached_fork_origin():
        return "a subagent cannot ask the user. Report to the parent that a restart is needed"
    if context._is_cron_approval_context():
        return "a cron job has no user to ask. Say in the job's output that a restart is needed"
    if os.environ.get("HERMES_KANBAN_TASK"):
        return "a kanban worker has no user to ask. Say in the handback that a restart is needed"
    # Only a turn the gateway itself runs reaches the turn-end step that arms the request.
    if runner is None or not session_key or session_key not in runner._running_agents:
        return "this is not a running gateway chat turn"
    if (context._is_single_query_approval_context() or gate._unattended_platform_without_approver()
            or gate._gateway_notify_cb(session_key) is None or not context.approver_attached()):
        return "nobody who can approve is connected to this session"
    return None


def _requester() -> str:
    """The person whose message this turn answers, or what started a turn no person did."""
    actor, name, platform = (get_session_env(f"HERMES_SESSION_{key}", "") for key in (
        "ACTOR_ID", "ACTOR_NAME", "PLATFORM"))
    if starter := context._unattended_turn_starter():  # its source still carries the chat's user, who did not ask
        return f"{platform}: agent, in a turn started by {starter}"
    who = f"{platform}:{actor}" if actor else f"{platform}: agent, no single sender"
    return f"{name} ({who})" if name else who


def _filed(request, note: str) -> str:
    return json.dumps({"success": True, "status": note, "request_id": request.request_id,
                       "requester": request.requester, "reason": request.reason,
                       "applies": "the gateway restarts after this turn ends and its reply is delivered, then this "
                                  "session resumes. Finish the turn now; do not restart it any other way."},
                      ensure_ascii=False)


def gateway_restart_tool(reason: str) -> str:
    reason = " ".join(str(reason or "").split())[:_MAX_REASON_CHARS]
    if not reason:
        return tool_error("gateway_restart needs a reason. Nothing was filed.")
    runner, session_key = _runner(), context.get_current_session_key("")
    if refusal := _nobody_to_ask(runner, session_key):
        return tool_error(f"gateway_restart needs the user's yes, and {refusal}. Nothing was filed.")
    coordinator = runner._get_deferred_restart_coordinator()
    if pending := coordinator.pending_for_session(session_key):
        return _filed(pending, "already filed")
    verdict = request_elicitation_consent(
        f"Restart the gateway: {reason}",
        "Restarts the Hermes gateway after this turn ends. Every chat on this gateway is affected. "
        "This approval covers one restart.",
        surface="gateway-restart", title="Restart the gateway?",
        always_ask=True)  # approvals.mode: off does not answer it: each restart needs the owner's yes
    if verdict != "accept":
        why = "the user did not answer" if verdict == "cancel" else "it was not approved"
        return tool_error(f"The gateway restart was not filed: {why}. Do not retry it or restart another way.")
    with _FILE_LOCK:
        if pending := coordinator.pending_for_session(session_key):
            return _filed(pending, "already filed")
        request = coordinator.submit_approved(session_key=session_key, reason=reason, requester=_requester())
    logger.warning("PHASE=gateway_restart_filed request=%s session=%s requester=%s reason=%s",
                   request.request_id, session_key, request.requester, reason)
    return _filed(request, "filed")


def check_gateway_restart_requirements() -> bool:
    return systemd_scope._is_supervised_gateway_process()


GATEWAY_RESTART_SCHEMA = {
    "name": "gateway_restart",
    "description": (
        "Request a restart of the gateway process this chat runs in. Asks the user to approve, then restarts after "
        "your current turn ends; this session resumes afterwards. The only way to restart it from here: shell "
        "restart commands are refused."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "reason": {"type": "string",
                       "description": "Why the restart is needed. Shown to the user and to you after the restart."},
        },
        "required": ["reason"],
    },
}


registry.register(
    name="gateway_restart", toolset="terminal", schema=GATEWAY_RESTART_SCHEMA,
    handler=lambda args, **kw: gateway_restart_tool(reason=args.get("reason", "")),
    check_fn=check_gateway_restart_requirements, emoji="🔄",
)
