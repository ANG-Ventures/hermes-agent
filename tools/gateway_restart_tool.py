"""``gateway_restart``: an agent asks for a restart of the gateway it runs in.

The terminal guard refuses a restart command typed inside the gateway (it would kill its own turn). This is the
call that refusal names. Where the host's restart gate (``fleet/restart-approval.py``) holds an unspent record of the
owner's own message for this gateway, that is the yes: the call spends the record and asks nobody. Otherwise it asks
through the ordinary approval prompt, every time and whatever ``approvals.mode`` says, and files a deferred request
(``gateway/deferred_restart.py``) only on a yes from an admin listed for the chat (or the gateway's one owner, in
their direct chat), whatever ``approvals.approvers`` says: a restart cuts every chat on the gateway. The gateway
restarts once the calling turn has ended and its reply is delivered; the session then resumes.
"""

import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, NamedTuple

from agent.delegation_context import is_delegated_child_context
from agent.turn_facade import detached_fork_origin
from approval import context, gate
from approval.prompt import request_elicitation_consent
from gateway import systemd_scope
from gateway.owner_reach import configured_owner_ids
from gateway.pairing import _configured_allowlist
from gateway.session_context import bridge_session_env, get_session_env
from gateway.session_identity import identity_of
from gateway.slash_access import is_private_chat, policy_for_runner_source
from hermes_constants import fleet_home_for, get_hermes_home, get_process_hermes_home, profile_layout_name
from terminal_backends.local import served_profile_child_env
from tools.registry import registry, tool_error

logger = logging.getLogger(__name__)

_FILE_LOCK = threading.Lock()  # parallel calls in one turn file one request
_MAX_REASON_CHARS = 500
_GATE_CALLER = "gateway_restart"  # the name the gate writes on a record this tool spends
# Variables by which a deploy script tells the gate whose word it spends, and from which directory. One the gateway
# happens to have inherited must not answer that for a chat turn.
_GATE_OVERRIDES = ("RESTART_APPROVAL", "WINDOW_CALLER_", "HERMES_PROFILE")
_GATE_TIMEOUT_S = 90  # the gate reads his message back from the chat, for some chats over ssh (45 s there)


class _Word(NamedTuple):
    """The owner's recorded message, as the gate read it back from the chat."""

    file: str  # the record's name; another record can take its place under the same name
    key: str  # the message itself: what the gate marks as used when it is spent


def _runner():
    ref = getattr(sys.modules.get("gateway.run"), "_gateway_runner_ref", None)
    return ref() if callable(ref) else None


def _not_a_chat_turn(runner, session_key: str) -> str | None:
    """Why this call is not made by a chat turn of this gateway, or None."""
    if is_delegated_child_context() or detached_fork_origin():
        return "a subagent cannot ask the user. Report to the parent that a restart is needed"
    if context._is_cron_approval_context():
        return "a cron job has no user to ask. Say in the job's output that a restart is needed"
    if os.environ.get("HERMES_KANBAN_TASK"):
        return "a kanban worker has no user to ask. Say in the handback that a restart is needed"
    # Only a turn the gateway itself runs reaches the turn-end step that arms the request.
    if runner is None or not session_key or session_key not in runner._running_agents:
        return "this is not a running gateway chat turn"
    return None


def _nobody_to_ask(session_key: str) -> str | None:
    """Why no person can be asked from this chat turn, or None."""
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


def _gate_scope() -> str:
    """The name the gate knows this gateway by, read from the same home and by the same rule as the gate's root."""
    return profile_layout_name(get_process_hermes_home()) or "default"


def _gate_check(*args: str, caller: str = _GATE_CALLER) -> tuple[bool, dict[str, Any], str]:
    """One ``check`` of the host's restart gate for this gateway: ``(approved, its JSON answer, why not)``.

    The gate alone judges a record (whose message it is, scope, expiry, spent, whose session recorded it). It runs with
    this turn's session identity, the one the agent's own shell recorded the message under, on the records of the
    installation this gateway belongs to."""
    # Not get_default_hermes_root: it gives an installation nested below ~/.hermes the outer one's records.
    root = fleet_home_for(get_process_hermes_home())
    script = root / "fleet" / "restart-approval.py"
    if not script.is_file():
        return False, {}, "this host has no restart gate"
    env = bridge_session_env({name: value for name, value in
                              served_profile_child_env(target_home=get_hermes_home()).items()
                              if not name.startswith(_GATE_OVERRIDES)})
    env["HERMES_HOME_ROOT"] = str(root)  # the gate falls back to ~/.hermes, which can be another installation
    try:
        done = subprocess.run(
            [sys.executable, str(script), "check", "--json", "--scope", _gate_scope(), "--caller", caller,
             "--holder-pid", str(os.getpid()), "--require-interrupt", *args],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
            timeout=_GATE_TIMEOUT_S)
        answer = json.loads(done.stdout)
        if not isinstance(answer, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        logger.warning("The restart gate gave no answer: %s", type(exc).__name__)
        return False, {}, f"the restart gate gave no answer ({type(exc).__name__})"
    return done.returncode == 0 and answer.get("approved") is True, answer, done.stderr.strip()


def _recorded_word() -> _Word | None:
    """The unspent record of the owner's own message that covers this gateway, or None.

    ``verified`` is on a record only when the gate has read the message back from the chat in this very check. It asks
    that for the gateway that needs his word; a bare quote or a standing-policy record never has it."""
    approved, answer, _why = _gate_check("--peek")
    records = answer.get("records") or []
    if not approved or len(records) != 1 or not (key := (records[0].get("verified") or {}).get("key")):
        return None
    return _Word(Path(records[0]["file"]).name, key)


def _spent_for(answer: dict[str, Any], request_id: str) -> bool:
    """Whether the gate's *answer* holds a spend for this gateway by this one request: a spend names its caller."""
    return any(((row.get("consumed") or {}).get(_gate_scope()) or {}).get("caller") == f"{_GATE_CALLER}:{request_id}"
               for row in answer.get("records") or [])


def why_not_spent(record: str, request_id: str) -> str | None:
    """None when the gate says *record* was spent for the request *request_id*, else why that is not known.

    For a boot that finds the request still held. It names the record, because a newer one would hide a spent one."""
    if not record:
        return "it names no recorded word of the owner"
    _unspent, answer, why = _gate_check("--peek", "--expect-id", record)
    if _spent_for(answer, request_id):
        return None
    return (not answer and why) or f"the restart gate shows no spend of {record} for it"


def _spend(word: _Word, request_id: str) -> str | None:
    """Spend *word* for the request *request_id*: None when it is spent, else why not, for the agent.

    The gate spends it only while the record still holds that very message. A gate that dies or times out may have spent
    it first. The gate's own record then says so: a spend names its scope and its caller, here this one request."""
    record, caller = word.file, f"{_GATE_CALLER}:{request_id}"
    this_word = ("--expect-id", record, "--expect-message", word.key)
    spent, answer, why = _gate_check(*this_word, caller=caller)
    if spent:
        return None
    if answer.get("approved") is False:  # he has answered: the reason goes to the agent, no second question to him
        return f"The owner's word is recorded ({record}), but the restart gate did not release it: {why} Nothing was filed."
    unspent, answer, _why = _gate_check("--peek", *this_word)
    if unspent:
        return f"The owner's word is recorded ({record}) and still unspent, but {why}. Nothing was filed. Call this again."
    if _spent_for(answer, request_id):
        return None
    return (f"The owner's word ({record}) may have been spent, and nothing was filed: {why}, and it does not say now "
            "whether the word is spent. No restart will happen. Tell the owner so; a new restart may need a new word.")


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
    if refusal := _not_a_chat_turn(runner, session_key):
        return tool_error(f"gateway_restart needs an admin's yes, and {refusal}. Nothing was filed.")
    coordinator = runner._get_deferred_restart_coordinator()

    def filed(request, approval: str) -> str:
        logger.warning("PHASE=gateway_restart_filed request=%s session=%s requester=%s approval=%s reason=%s",
                       request.request_id, session_key, request.requester, approval, reason)
        return _filed(request, "filed")

    with _FILE_LOCK:
        if pending := coordinator.pending_for_session(session_key):
            return _filed(pending, "already filed")
        if word := _recorded_word():
            # Stored first, spent second: his word is used once, so no write that can fail may follow the spend.
            try:
                request = coordinator.submit_held(session_key=session_key, reason=reason, requester=_requester(),
                                                  approval_record=word.file)
            except OSError as exc:
                return tool_error(f"The restart request could not be stored ({type(exc).__name__}). Nothing was filed, "
                                  f"and the owner's word ({word.file}) is still unspent.")
            if refusal := _spend(word, request.request_id):
                coordinator.withdraw_held(request)
                return tool_error(refusal)
            coordinator.approve_held(request)
            return filed(request, word.file)
    if refusal := _nobody_to_ask(session_key):
        return tool_error(f"gateway_restart needs an admin's yes, and {refusal}. Nothing was filed.")
    who, approvers, refusal = _approvers(runner, session_key)
    if refusal:
        return tool_error(f"gateway_restart needs a yes, and {refusal}. Nothing was filed. The owner can send /restart.")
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
        return filed(coordinator.submit_approved(session_key=session_key, reason=reason, requester=_requester()), "prompt")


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
