"""``gateway_restart``: an agent asks for a restart of the gateway it runs in.

The terminal guard refuses a restart command typed inside the gateway (it would kill its own turn). This is the
call that refusal names. On a host with a restart gate (``fleet/restart-approval.py``) the yes is the owner's own message:
the call spends the gate's unspent record of it, or has the gate record the message ``owner_message`` names and spends
that. With no message, ``waiting_commit`` asks the gate to release the restart by the owner's standing rule instead; the
gate alone decides whether it has one and whether it holds now. It never prompts there. On a host without one it asks through the ordinary approval prompt, every time
and whatever ``approvals.mode`` says, and files a deferred request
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

_NEEDS_HIS_MESSAGE = (
    "Nothing was filed, and nobody was asked: this restart needs a message in which the owner says to restart. If he has "
    "said so, call this again with owner_message set to the ref of that message. If he has not, say in an ordinary chat "
    "message that a restart is needed and why, and use the ref of his answer. Where his standing rule allows it, a restart "
    "that loads finished code needs no message: pass waiting_commit, the merged commit on disk that waits for it.")
_GATE_RULE = "rule:own-gateway"  # the gate's name for that standing rule


class _Word(NamedTuple):
    """The owner's recorded message, as the gate read it back from the chat."""

    file: str  # the record's name; another record can take its place under the same name
    key: str  # the message itself: what the gate marks as used when it is spent. "" where the gate did not read it back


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


def _gate_script() -> Path | None:
    """The restart gate of the installation this gateway belongs to, or None on a host that has none."""
    # Not get_default_hermes_root: it gives an installation nested below ~/.hermes the outer one's records.
    script = fleet_home_for(get_process_hermes_home()) / "fleet" / "restart-approval.py"
    return script if script.is_file() else None


def _run_gate(script: Path, *args: str, timeout: float) -> subprocess.CompletedProcess[str]:
    """One call of the gate with this turn's session identity, the one the agent's own shell records a message under,
    on the records of the installation *script* belongs to."""
    env = bridge_session_env({name: value for name, value in
                              served_profile_child_env(target_home=get_hermes_home()).items()
                              if not name.startswith(_GATE_OVERRIDES)})
    # The gate falls back to ~/.hermes, which can be another installation.
    env["HERMES_HOME_ROOT"] = str(script.parents[1])
    return subprocess.run([sys.executable, str(script), *args], env=env, stdin=subprocess.DEVNULL, capture_output=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def _gate_check(*args: str, caller: str = _GATE_CALLER, timeout: float = _GATE_TIMEOUT_S) -> tuple[bool, dict[str, Any], str]:
    """One ``check`` of the host's restart gate for this gateway: ``(approved, its JSON answer, why not)``.

    The gate alone judges a record (whose message it is, scope, expiry, spent, whose session recorded it)."""
    if (script := _gate_script()) is None:
        return False, {}, "this host has no restart gate"
    try:
        done = _run_gate(script, "check", "--json", "--scope", _gate_scope(), "--caller", caller,
                         "--holder-pid", str(os.getpid()), "--require-interrupt", *args, timeout=timeout)
        answer = json.loads(done.stdout)
        if not isinstance(answer, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        logger.warning("The restart gate gave no answer: %s", type(exc).__name__)
        return False, {}, f"the restart gate gave no answer ({type(exc).__name__})"
    return done.returncode == 0 and answer.get("approved") is True, answer, done.stderr.strip()


def _recorded_word() -> tuple[_Word | None, str]:
    """The unspent record of the owner's own message that covers this gateway, or None and what the gate said.

    Where the gateway needs his word, the gate reads the message back from the chat in this very check and says so in
    ``verified``. For any other gateway it does not, and the message it read when the record was made has to do. A bare
    quote or a standing-policy record is no message of his."""
    approved, answer, why = _gate_check("--peek")
    records = answer.get("records") or []
    if not approved or len(records) != 1:
        return None, why
    record = records[0]
    key = (record.get("verified") or {}).get("key") or ""
    if not key and (not record.get("message") or str(record.get("source") or "").startswith("policy:")):
        return None, why
    return _Word(Path(record["file"]).name, key), ""


def _record_word(script: Path, owner_message: str, reason: str) -> str | None:
    """Have the gate record the message *owner_message* names as his word for this gateway: None, or why it did not."""
    try:  # "=": a value of the model's that starts with a dash is a value, not another flag
        done = _run_gate(script, "record", f"--message={owner_message}", "--scope", _gate_scope(), f"--reason={reason}",
                         f"--recorded-by={_requester()}", timeout=_GATE_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("The restart gate did not finish recording: %s", type(exc).__name__)
        return (f"The restart gate gave no answer ({type(exc).__name__}) about {owner_message}. Nothing was filed. "
                "Call this again with the same owner_message.")
    if done.returncode == 0:
        return None
    venue = owner_message.partition(":")[0] if ":" in owner_message else "unknown"
    return (f"The restart gate did not take {owner_message} (venue: {'discord' if venue == 'https' else venue}): "
            f"{done.stderr.strip() or f'it gave no reason (exit {done.returncode})'}\nNothing was filed.")


def _record_rule(script: Path, waiting_commit: str, reason: str) -> tuple[_Word | None, str]:
    """Have the gate record a release by the owner's standing rule for *waiting_commit*: the record, or why it did not.

    The gate judges the rule (who asks, what waits, how long ago the last restart was), here and again at the spend."""
    try:
        done = _run_gate(script, "record", f"--source={_GATE_RULE}", "--scope", _gate_scope(),
                         f"--waiting={waiting_commit}", f"--reason={reason}", f"--recorded-by={_requester()}",
                         timeout=_GATE_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("The restart gate did not finish recording: %s", type(exc).__name__)
        return None, f"The restart gate gave no answer ({type(exc).__name__}). Nothing was filed. Call this again."
    if done.returncode == 0 and (path := done.stdout.strip()):
        return _Word(Path(path).name, ""), ""
    why = done.stderr.strip() or f"it gave no reason (exit {done.returncode})"
    return None, f"The restart gate did not release this by the owner's standing rule: {why}\nNothing was filed."


def _spent_for(answer: dict[str, Any], request_id: str) -> bool:
    """Whether the gate's *answer* holds a spend for this gateway by this one request: a spend names its caller."""
    return any(((row.get("consumed") or {}).get(_gate_scope()) or {}).get("caller") == f"{_GATE_CALLER}:{request_id}"
               for row in answer.get("records") or [])


def was_spent(record: str, request_id: str, *, timeout: float) -> bool:
    """Whether the gate says *record* was spent for the request *request_id*. Raises when it gives no usable answer.

    For a boot that finds the request still held. It names the record, because a newer one would hide a spent one."""
    _unspent, answer, why = _gate_check("--peek", "--expect-id", record, timeout=timeout)
    if not answer and why:
        raise RuntimeError(why)
    return _spent_for(answer, request_id)


def _spend(word: _Word, request_id: str) -> str | None:
    """Spend *word* for the request *request_id*: None when it is spent, else why not, for the agent.

    The gate spends it only while the record still holds that very message. A gate that dies or times out may have spent
    it first. The gate's own record then says so: a spend names its scope and its caller, here this one request."""
    record, caller = word.file, f"{_GATE_CALLER}:{request_id}"
    this_word = ("--expect-id", record, *(("--expect-message", word.key) if word.key else ()))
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


def _newly_filed(request, approval: str) -> str:
    logger.warning("PHASE=gateway_restart_filed request=%s session=%s requester=%s approval=%s reason=%s",
                   request.request_id, request.session_key, request.requester, approval, request.reason)
    return _filed(request, "filed")


def _file_on_his_word(script: Path, coordinator, session_key: str, reason: str, owner_message: str,
                      waiting_commit: str) -> str:
    """The call on a host with a restart gate: his recorded word, the message *owner_message* names, or with neither his
    standing rule for *waiting_commit* files the request. Nobody is prompted, whatever comes of it. Runs under
    ``_FILE_LOCK``."""
    word, why = _recorded_word()
    if word is None and not owner_message and waiting_commit:
        word, refusal = _record_rule(script, waiting_commit, reason)
        if word is None:
            return tool_error(refusal)
    if word is None and not owner_message:
        if why.startswith("the restart gate gave no answer"):
            return tool_error(f"Nothing was filed: {why}. Call this again; if that repeats, tell the owner so.")
        return tool_error(_NEEDS_HIS_MESSAGE)
    if word is None:
        if refusal := _record_word(script, owner_message, reason):
            return tool_error(refusal)
        word, why = _recorded_word()
        if word is None:
            return tool_error(f"The restart gate recorded {owner_message} but does not release it: {why} Nothing was filed.")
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
    return _newly_filed(request, word.file)


def gateway_restart_tool(reason: str, owner_message: str = "", waiting_commit: str = "") -> str:
    reason = " ".join(str(reason or "").split())[:_MAX_REASON_CHARS]
    if not reason:
        return tool_error("gateway_restart needs a reason. Nothing was filed.")
    runner, session_key = _runner(), context.get_current_session_key("")
    if refusal := _not_a_chat_turn(runner, session_key):
        return tool_error(f"gateway_restart needs an admin's yes, and {refusal}. Nothing was filed.")
    coordinator = runner._get_deferred_restart_coordinator()
    with _FILE_LOCK:
        if pending := coordinator.pending_for_session(session_key):
            return _filed(pending, "already filed")
        if script := _gate_script():
            return _file_on_his_word(script, coordinator, session_key, reason, str(owner_message or "").strip(),
                                     str(waiting_commit or "").strip())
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
        return _newly_filed(
            coordinator.submit_approved(session_key=session_key, reason=reason, requester=_requester()), "prompt")


def check_gateway_restart_requirements() -> bool:
    return systemd_scope._is_supervised_gateway_process()


GATEWAY_RESTART_SCHEMA = {
    "name": "gateway_restart",
    "description": (
        "Request a restart of the gateway process this chat runs in. It restarts after your current turn ends, then "
        "this session resumes. When the owner has said to restart, pass owner_message, the ref of that message, on the "
        "first call: nobody is asked again. If he has not and finished code waits for the restart, pass waiting_commit: "
        "his standing rule may allow it without a message. If that is refused, say in an ordinary chat message that a "
        "restart is needed and why, and pass the ref of his answer. (A host with no restart gate asks an admin to approve instead.) The "
        "only way to restart it from here: shell restart commands are refused."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "reason": {"type": "string",
                       "description": "Why the restart is needed. Shown to the user and to you after the restart."},
            "owner_message": {"type": "string",
                              "description": "Ref of the message in which the owner said to restart: a Discord message "
                                             "link, telegram:<message id>, matrix:<event id>, imessage:<guid>, "
                                             "answer:<question id> (his tap on your question) or ask:<id>."},
            "waiting_commit": {"type": "string",
                               "description": "With no owner_message: sha of the merged commit on disk that the restart "
                                              "loads, or the name of the changed settings file (config.yaml)."},
        },
        "required": ["reason"],
    },
}


registry.register(
    name="gateway_restart", toolset="terminal", schema=GATEWAY_RESTART_SCHEMA,
    handler=lambda args, **kw: gateway_restart_tool(
        reason=args.get("reason", ""), owner_message=args.get("owner_message", ""),
        waiting_commit=args.get("waiting_commit", "")),
    check_fn=check_gateway_restart_requirements, emoji="🔄",
)
