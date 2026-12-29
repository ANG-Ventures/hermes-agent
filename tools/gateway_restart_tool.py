"""``gateway_restart``: an agent asks for a restart of the gateway it runs in.

The terminal guard refuses a restart command typed inside the gateway (it would kill its own turn). This is the
call that refusal names. It asks through the ordinary approval prompt, every time and whatever
``approvals.mode`` says, and files a deferred request (``gateway/deferred_restart.py``) only on a yes from an
admin listed for the chat (or the gateway's one owner, in their direct chat), whatever ``approvals.approvers``
says: a restart cuts every chat on the gateway. The gateway restarts once the calling turn has ended and its reply
is delivered; the session then resumes.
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
from gateway.owner_reach import configured_owner_ids
from gateway.pairing import _configured_allowlist
from gateway.session_context import get_session_env
from gateway.session_identity import identity_of
from gateway.slash_access import is_private_chat, policy_for_runner_source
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
            or gate._gateway_notify_cb(session_key) is None or not context.approver_attached()):  # approval-gate-ok: channel lookup, asks nobody
        return "nobody who can approve is connected to this session"
    return None


def _runs_in_the_receiving_bots_profile(runner, source) -> bool:
    """False when a ``profile_routes`` entry sent the message to another profile, or no record names its bot."""
    if (identity := identity_of(source)) is None:
        return not runner.config.multiplex_profiles
    return identity.transport_profile == identity.runtime_profile and not identity.transport_inferred


def _is_owner(runner, source, user: str) -> bool:
    """Whether *user* is the one person this gateway already knows as its owner on the chat's platform: an account in
    the host's ``gateway.owner_reach.owner_ids``, or, with no entry there, the only id the platform's allowed-users
    setting names. That setting is read in the profile running this turn, so it counts only for that profile's bot."""
    platform = source.platform.value
    if accounts := configured_owner_ids().get(platform):
        return user in accounts
    return (_runs_in_the_receiving_bots_profile(runner, source)
            and (_configured_allowlist(platform) or ("", ()))[1] == [user])


def _approvers(runner, session_key: str) -> tuple[str, list[str], str | None]:
    """``(who may say yes, their ids beside the listed admins, why nobody here can or None)``.

    The chat's LISTED slash-command admins, as for ``session_model``'s target: no list means nobody, unlike for a
    typed command. A direct chat with no list falls back to the gateway's one owner."""
    entry = runner.session_store._entries.get(session_key)
    source = runner._restored_source(entry) if entry is not None else None
    if source is None:
        return "", [], "this session has no chat whose admins could be asked"
    policy = policy_for_runner_source(runner, source)
    platform, private, user = source.platform.value, is_private_chat(source), str(source.user_id or "")
    who = f"an admin listed in {platform}'s extra.{policy.admin_key}"
    if policy.admin_user_ids:
        # The answer is matched by exact id, so name the admin by the id this chat sends (a WhatsApp JID, not a number).
        if policy.is_admin(user):
            return who, [user], None
        return who, [], f"only {who} may give it, and the person in this chat is not" if private else None
    if private and user and _is_owner(runner, source, user):
        return "the owner of this gateway", [user], None
    return who, [], f"only {who} may give it, and nobody is listed there (the owner can add their id in config.yaml)"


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
        return tool_error(f"gateway_restart needs an admin's yes, and {refusal}. Nothing was filed.")
    who, approvers, refusal = _approvers(runner, session_key)
    if refusal:
        return tool_error(f"gateway_restart needs a yes, and {refusal}. Nothing was filed. The owner can send /restart.")
    coordinator = runner._get_deferred_restart_coordinator()
    if pending := coordinator.pending_for_session(session_key):
        return _filed(pending, "already filed")
    verdict = request_elicitation_consent(  # approval-gate-ok: a restart needs the owner's yes, also with approvals off
        f"Restart the gateway: {reason}",
        f"Only {who} can approve. Restarts the Hermes gateway after this turn ends; every chat on this gateway is "
        "affected. This approval covers one restart.",
        surface="gateway-restart", title="Restart the gateway?",
        always_ask=True,  # approvals.mode: off does not answer it: each restart needs the owner's yes
        only_approvers=approvers)
    if verdict != "accept":
        why = "no admin answered" if verdict == "cancel" else "it was not approved"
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
        "Request a restart of the gateway process this chat runs in. Asks an admin to approve, then restarts after "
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
