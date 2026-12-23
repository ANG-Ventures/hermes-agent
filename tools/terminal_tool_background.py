"""Background-process launch path: ``terminal(background=true)`` spawns a tracked
process via the process registry (Popen locally, ``env.execute`` in a sandbox),
stamps gateway routing metadata for completion / watch-pattern notifications and
returns the JSON result. Lazy ``tools.terminal_tool`` imports keep the origin's
monkeypatch points authoritative.
"""

import json
import logging
import sys
from typing import Any, List, Optional

from tools.user_device.routes import current_call

logger = logging.getLogger("tools.terminal_tool")

# A silent background process (no notify_on_complete / watch_patterns) is right
# only for servers/watchers; for bounded tasks the agent almost always wanted a
# notification and forgot the flag, so nudge it (cheap false positive).
_SILENT_BACKGROUND_HINT = (
    'background=true without notify_on_complete=true means this process runs SILENTLY — you '
    'will not be told when it exits. If this is a bounded task (test suite, build, CI poller, '
    'deploy, anything with a defined end), you almost certainly wanted notify_on_complete=true '
    'so the system pings you on exit. Re-launch with notify_on_complete=true, or block on it with '
    "process_manage(action='wait', session_id=..., timeout=...) to learn the outcome. Only "
    'ignore this hint for genuine long-lived processes that never exit (servers, watchers, '
    'daemons).'
)

# display.background_process_agent_notify=empty-success drops a completion that exits 0
# with empty output. Jobs launched as `( cmd > log 2>&1; echo EXIT=$? >> log )` look exactly
# like that, so the agent waits for a wake that never comes; say so at launch. The suggested
# ending re-exits with the saved status: a bare trailing `echo` would make every job exit 0.
_EMPTY_SUCCESS_NOTIFY_HINT = (
    'Completion wake mode is empty-success: this job wakes you only if it exits non-zero or '
    'prints output. If its output is redirected to a file, end the command with a final echo '
    'to stdout that keeps the exit status (for example: `; rc=$?; echo "done rc=$rc"; exit $rc`) '
    'or it will finish silently.'
)

# Homebrewed CI pollers built on `gh pr view --json statusCheckRollup` or
# `gh pr checks | jq` fail silently in known ways (block-buffered stdout never
# reaches capture, jq null-key edge cases exit the loop, conclusion-vs-status
# confusion declares all-green early, TTY-only banners never appear piped).
# Detector is deliberately narrow: the canonical column-2 awk poller is fine.
_HOMEBREW_CI_POLLER_HINT = (
    'This looks like a homebrewed CI poller built from `gh pr view --json statusCheckRollup` '
    'and/or `gh pr checks | jq`. That shape has burned us repeatedly in hermes-agent dev work '
    '(PRs #31329, #31448, #31695, #31709, #31745, #32264, #33131) — stdout buffering kills '
    'output capture, jq null-key edge cases silently exit the loop, conclusion-vs-status field '
    'confusion exits early with bogus all-green verdicts, TTY-only summary banners never '
    'appear when piped. Use the canonical snippets in the green-ci-policy skill instead: the '
    'exit-code-driven `gh pr checks $PR >/dev/null` (rc 0 = green, 8 = pending, else fail) for '
    'exit-on-first-fail behavior, or the column-2 awk-on-tabs poller (`awk -F"\\t" '
    '"$2==\\"pending\\""`) for sharded matrices. Load '
    "skill_view(name='github/hermes-agent-dev', file_path='references/green-ci-policy.md') for "
    'the verbatim snippets. If you must roll a custom loop with rich structured output, write '
    "each tick to a known file (`tee -a $TMPDIR/ci.log`) and rely on `process_manage(action='log')` to "
    'read THAT file — do not rely on background-process stdout capture for line-buffered shell '
    'loops.'
)

# A foreground call whose only backgrounding was a trailing `&` is spawned as background=true.
_AUTO_BACKGROUND_NOTE = (
    "Ran in the background (the trailing & was converted to background=true; Hermes tracks the "
    "process). Do NOT re-run it. Use process_manage (poll/log/wait/kill, session_id above) to check it."
)

_ASYNC_UNSUPPORTED_NOTE = (
    'notify_on_complete / watch_patterns are not available in this session — it cannot receive '
    'an async completion after the turn ends (a one-shot runner such as `hermes -z`, a /bg '
    'background task, a cron job, a Kanban worker, a hosted agent, or a stateless HTTP endpoint). The process is running in the '
    "background; block on its result with process_manage(action='wait', session_id=..., timeout=120), "
    "repeating the wait while it runs, instead of polling."
)

# A finite run's turn waits for its own notify_on_complete processes before it ends.
_FINITE_DELIVERY_NOTE = (
    "This is a one-shot run: when you end your turn, Hermes waits for this process and gives you its exit code "
    "and output before the run finishes. Do NOT poll it; do other work or end your turn."
)

# proc_session attribute -> HERMES_SESSION_* env var carrying it.
_ROUTING_FIELDS = (
    ("watcher_chat_id", "HERMES_SESSION_CHAT_ID"),
    ("watcher_user_id", "HERMES_SESSION_USER_ID"),
    ("watcher_user_name", "HERMES_SESSION_USER_NAME"),
    ("watcher_thread_id", "HERMES_SESSION_THREAD_ID"),
    ("watcher_message_id", "HERMES_SESSION_MESSAGE_ID"),
    # The spawning conversation's session-db id lets the gateway's completion
    # pre-flight drop the notification if the user closed this session (/new)
    # before the process finished, instead of injecting it into the NEW one.
    ("parent_session_id", "HERMES_SESSION_ID"),
)


def _looks_like_homebrew_ci_poller(command: str) -> bool:
    has_gh = "gh pr view" in command or "gh pr checks" in command
    has_jq = " jq " in command or "| jq" in command or "$(jq" in command
    # `gh pr checks` doesn't emit JSON, so piping it to jq is confused intent.
    return "statusCheckRollup" in command or (has_gh and has_jq)


def _stamp_gateway_routing(proc_session, get_session_env) -> None:
    """Copy the spawning chat's routing metadata onto the process session so
    completion / watch notifications reach the right chat/thread."""
    platform = get_session_env("HERMES_SESSION_PLATFORM", "")
    if not platform:
        return
    proc_session.watcher_platform = platform
    for attr, var in _ROUTING_FIELDS:
        setattr(proc_session, attr, get_session_env(var, ""))


def _spawn(process_registry, *, env, env_type, command, cwd, effective_task_id, task_id,
           session_key, effective_pty, persist_on_release: bool = False,
           durable_output: bool = False, allow_cwd_fallback: bool = False):
    from tools.user_device.binding import current_process_owner  # health: allow PLC0415 -- breaks circular import with tools.terminal_tool
    # The device environment is shared by a chat and its children, not the owner of their jobs.
    call = current_call.get() if env_type == "device" else None
    if call is not None and call.active:
        task_id = call.owner_task_id
    owner = current_process_owner() or task_id or effective_task_id
    common = dict(command=command, cwd=cwd, task_id=effective_task_id,
                  owner_task_id=owner, session_key=session_key,
                  persist_on_release=persist_on_release)
    if env_type == "local":
        return process_registry.spawn_local(
            env_vars=env.env if hasattr(env, 'env') else None, use_pty=effective_pty,
            # Fork t_1191e078: file-backed output so a notify child survives a gateway
            # restart and still reports; a plain background spawn stays in-memory.
            durable_output=durable_output, restore_login_path=True, **common)
    session = process_registry.spawn_via_env(env=env, allow_cwd_fallback=allow_cwd_fallback, **common)
    if call is not None and call.active:
        call.background_id = session.id
    return session


def _apply_async_support(proc_session, result_data, notify_on_complete, watch_patterns):
    """Sessions that can't route a completion back after the turn ends (stateless HTTP, one-shot
    Kanban workers) drop the flags and tell the agent to wait. A finite turn keeps
    ``notify_on_complete``: it waits for the completion itself before ending
    (``agent.turn_finite_completions``). Otherwise stamp gateway routing. Returns (notify, watch_patterns)."""
    if not (notify_on_complete or watch_patterns):
        return notify_on_complete, watch_patterns
    from gateway.session_context import async_delivery_supported, get_session_env
    from terminal_backends.hosted_scope import hosted_scope
    from tools.process_registry_wait_policy import finite_turn_delivers_completions  # health: allow PLC0415 -- lazy like the gateway import above (spawn path stays import-light)

    # The finite stop gate takes this completion; the gateway watcher is held until the turn ends
    # (a completion taken by then is consumed), so one exit is never delivered twice.
    if notify_on_complete and finite_turn_delivers_completions():
        from gateway.session_finite import hold_for_finite_turn  # health: allow PLC0415 -- lazy like the gateway import above
        result_data["completion_delivery"] = _FINITE_DELIVERY_NOTE
        hold_for_finite_turn(proc_session)
        if async_delivery_supported():
            _stamp_gateway_routing(proc_session, get_session_env)
        return notify_on_complete, watch_patterns
    # A hosted agent's process is invisible outside its scope, and no notification consumer binds
    # that scope (the gateway watcher and every drain pass over it), so its notice could never land.
    if async_delivery_supported() and hosted_scope() is None:
        _stamp_gateway_routing(proc_session, get_session_env)
        return notify_on_complete, watch_patterns
    result_data["notify_on_complete"] = False
    result_data["notify_unsupported"] = _ASYNC_UNSUPPORTED_NOTE
    logger.info("background proc %s: async delivery unsupported on this "
                "session; notify_on_complete/watch_patterns disabled", proc_session.id)
    return False, None


def _register_completion_watcher(process_registry, proc_session, session_key) -> None:
    """Gateway mode: register a fast watcher so completion triggers a new
    agent turn (CLI mode uses the completion_queue directly).

    Armed on the live gateway loop right away: the post-turn drain alone leaves a
    process that finishes while its launching turn is still running unwatched, and
    the chat mute for as long as that turn lasts (#112033). Before the gateway
    serves, or while it stops, the descriptor waits in ``pending_watchers`` for the
    startup / post-turn drain instead."""
    proc_session.watcher_interval = 5
    watcher = {
        "session_id": proc_session.id, "check_interval": 5, "session_key": session_key,
        "platform": proc_session.watcher_platform,
        **{attr.removeprefix("watcher_"): getattr(proc_session, attr)
           for attr, _ in _ROUTING_FIELDS[:-1]},
        "notify_on_complete": True, "parent_session_id": proc_session.parent_session_id,
    }
    runner_ref = getattr(sys.modules.get("gateway.run"), "_gateway_runner_ref", None)
    runner = runner_ref() if callable(runner_ref) else None
    if runner is not None and runner.arm_process_watcher(watcher):
        return
    process_registry.pending_watchers.append(watcher)


def _delivery_agent_notify_mode(proc_session) -> str:
    """The agent-notify mode completion delivery will apply to *proc_session*, for the launch hint.

    Mirrors the exit branch of the process watcher in ``gateway/run_notifications.py``
    (``watcher.get("agent_notify_mode") or getattr(session, "agent_notify_mode", "")
    or self._load_background_agent_notify_mode()``). The watcher descriptor built by
    ``_register_completion_watcher`` carries no mode, so the order is: the process session's own
    ``agent_notify_mode``, then the serving runner's ``GatewayRunner._load_background_agent_notify_mode``
    (the EFFECTIVE config: ``${VAR}`` expansion and the managed overlay). Only with no gateway
    runner does ``resolve_agent_notify_mode()`` (the raw file) decide. ``""`` when the gateway
    loader fails, so no hint is promised that delivery may not honour.
    """
    own = getattr(proc_session, "agent_notify_mode", "")
    if own:
        return own
    runner_ref = getattr(sys.modules.get("gateway.run"), "_gateway_runner_ref", None)
    runner = runner_ref() if callable(runner_ref) else None
    loader = getattr(runner, "_load_background_agent_notify_mode", None) if runner is not None else None
    if callable(loader):
        try:
            return str(loader() or "")
        except Exception:
            logger.debug("background proc %s: gateway agent-notify mode unreadable",
                         getattr(proc_session, "id", "?"), exc_info=True)
            return ""
    from terminal_backends.process_registry import resolve_agent_notify_mode
    return resolve_agent_notify_mode()


def spawn_background_process(
    *, command: str, env: Any, env_type: str, effective_task_id: str, task_id: Optional[str],
    session_key: str, workdir: Optional[str], cwd: str, effective_pty: bool,
    cwd_key: Optional[str] = None,
    notify_on_complete: bool, watch_patterns: Optional[list[str]], approval_note: Optional[str],
    completion_output_chars: int = 0,
    pty_disabled_reason: Optional[str],
    heartbeat_seconds: int = 0,
    persist_on_release: bool = False,
    mounted_host: Optional[str] = None,
    resolved_cwd: Optional[str] = None,
    auto_backgrounded: bool = False,
    completion_required: bool = False,
) -> str:
    """Spawn *command* as a tracked background process and return the JSON result.

    ``resolved_cwd`` is the call's cwd already resolved by ``terminal_tool`` (the one its guards judged);
    it is launched as given. Without it the cwd is resolved here from ``workdir``/``cwd``.

    ``auto_backgrounded`` marks a trailing-`&` conversion: the result carries the conversion note
    and skips the silent-background hint, whose "re-launch" advice would start a second copy.

    ``completion_required``: the caller's flow depends on the completion turn (bot DM delivery), so the
    gateway delivers it even where model-requested exit notifications are off.

    Never inline-polls ``is_interrupted()``: the spawn detaches and returns
    exit_code 0 immediately, so the stale-interrupt kill cannot occur here.
    """
    from terminal_backends.process_registry import process_registry
    from tools.terminal_tool import (
        _redact_terminal_error_text, _resolve_command_cwd, _resolve_notification_flag_conflict,
    )

    from agent.delegation_context import is_delegated_child_context

    completion_requested = bool(notify_on_complete)
    child_notifications = is_delegated_child_context() and bool(notify_on_complete or watch_patterns)
    if child_notifications:
        notify_on_complete, watch_patterns = False, None

    effective_cwd = resolved_cwd if resolved_cwd is not None else _resolve_command_cwd(
        workdir=workdir, default_cwd=cwd, session_key=cwd_key or session_key, env_type=env_type,
        mounted_host=mounted_host if mounted_host is not None else getattr(env, "host_cwd", None),
        env=env,
    )
    try:
        proc_session = _spawn(
            process_registry, env=env, env_type=env_type, command=command, cwd=effective_cwd,
            effective_task_id=effective_task_id, task_id=task_id, session_key=session_key,
            effective_pty=effective_pty, persist_on_release=persist_on_release,
            durable_output=completion_requested,
            allow_cwd_fallback=not workdir,  # a named workdir is refused, never swapped for a parent
        )
        proc_session.completion_requested = completion_requested
        if completion_required:
            proc_session.completion_required = True
        result_data = {"output": "Background process started", "session_id": proc_session.id,
                       "pid": proc_session.pid, "exit_code": 0, "error": None}
        if child_notifications:
            result_data["notify_on_complete"] = False
            result_data["subagent_note"] = _SUBAGENT_NOTIFY_NOTE
        if persist_on_release:
            result_data["persist_on_release"] = True
        if effective_cwd:
            from terminal_backends.local import _msys_to_windows_path
            from tools.terminal_tool_result import _cwd_fallback_note
            # spawn_local resolves a dead cwd itself; spawn_via_env records where the sandbox fell back.
            used = getattr(proc_session, "cwd", None)
            if used and used not in (effective_cwd, _msys_to_windows_path(effective_cwd)):
                result_data["cwd_fallback"] = _cwd_fallback_note({"requested": effective_cwd, "used": used})
        if approval_note:
            result_data["approval"] = approval_note
        if pty_disabled_reason:
            result_data["pty_note"] = pty_disabled_reason
        if auto_backgrounded:
            result_data["auto_backgrounded"] = _AUTO_BACKGROUND_NOTE
        elif not notify_on_complete and not watch_patterns:
            result_data["hint"] = _SILENT_BACKGROUND_HINT
        if command and _looks_like_homebrew_ci_poller(command):
            existing = result_data.get("hint", "")
            result_data["hint"] = (existing + "\n\n" + _HOMEBREW_CI_POLLER_HINT if existing
                                   else _HOMEBREW_CI_POLLER_HINT)

        notify_on_complete, watch_patterns = _apply_async_support(
            proc_session, result_data, notify_on_complete, watch_patterns)
        watch_patterns, conflict_note = _resolve_notification_flag_conflict(
            notify_on_complete=bool(notify_on_complete), watch_patterns=watch_patterns, background=True,
        )
        if conflict_note:
            logger.warning("background proc %s: %s", proc_session.id, conflict_note)
            result_data["watch_patterns_ignored"] = conflict_note
        if notify_on_complete:
            if completion_output_chars:
                proc_session.completion_output_chars = int(completion_output_chars)
            # Not a bare flag write: a command that already exited would never queue its notice.
            process_registry.arm_completion_notice(proc_session)
            result_data["notify_on_complete"] = True
            if proc_session.watcher_platform:
                _register_completion_watcher(process_registry, proc_session, session_key)
                # A finite turn's stop gate hands the exit over itself, whatever the wake mode is.
                if "completion_delivery" not in result_data and _delivery_agent_notify_mode(proc_session) == "empty-success":
                    existing = result_data.get("hint", "")
                    result_data["hint"] = (existing + "\n\n" + _EMPTY_SUCCESS_NOTIFY_HINT if existing
                                           else _EMPTY_SUCCESS_NOTIFY_HINT)
            if heartbeat_seconds and "completion_delivery" in result_data:
                # A finite turn's stop gate delivers the completion only; nothing routes a heartbeat.
                result_data["heartbeat_ignored"] = "heartbeats are not delivered in a one-shot run"
            elif heartbeat_seconds:
                # Heartbeats ride the same delivery path as the completion notice, so they are
                # only armed where that notice can actually reach the agent.
                result_data["heartbeat_seconds"] = process_registry.arm_heartbeat(proc_session, heartbeat_seconds)
        elif heartbeat_seconds:
            result_data["heartbeat_ignored"] = "heartbeat needs notify=true delivery, which this session cannot receive"
        if watch_patterns:
            proc_session.watch_patterns = list(watch_patterns)
            result_data["watch_patterns"] = proc_session.watch_patterns
        return json.dumps(result_data, ensure_ascii=False)
    except Exception as e:
        return json.dumps({
            "output": "", "exit_code": -1,
            "error": _redact_terminal_error_text(f"Failed to start background process: {e}"),
        }, ensure_ascii=False)


_SUBAGENT_NOTIFY_NOTE = (
    "You are a subagent: this process's completion notice will NOT reach your parent, and the process is killed when "
    "you finish. Before you finish, either wait for it (process_manage wait), kill it, or hand it to your parent with "
    "process_manage(action='handoff', session_id=..., data='<purpose>') so the parent receives its completion. For CI "
    "watchers prefer returning the fact (PR number, SHA) and letting the parent watch."
)

_YIELDED_NOTE = (
    "The user sent a message while this command was running, so it was moved to the "
    "background WITHOUT being killed and is still running. You will be notified when it "
    "exits (notify_on_complete). Read the user's message and respond to it now; use "
    "process_manage(action='poll'|'wait'|'log', session_id=...) to check on this command."
)


def yield_to_background_handler(
    *, command: str, env_type: str, cwd: Optional[str], effective_task_id: str,
    task_id: Optional[str], session_key: str,
):
    """Build the ``yield_handler`` a foreground ``env.execute`` calls when the tool thread is
    asked to yield (a user message arrived mid-command). Local backend only: the live Popen
    is adopted by the process registry as a notify-on-complete background session and the
    partial output is returned to the model right away. Other backends return None (no
    adoptable host process) and the foreground wait continues."""
    if env_type != "local":
        return None

    def _handler(proc, output_so_far: str, held_back: str) -> dict:
        from terminal_backends.process_registry import process_registry
        from agent.delegation_context import is_delegated_child_context
        session = process_registry.adopt_local(
            proc, command=command, cwd=cwd, task_id=effective_task_id,
            owner_task_id=task_id or effective_task_id, session_key=session_key,
            output_so_far=output_so_far + held_back,
            notify_on_complete=not is_delegated_child_context())
        _stamp_routing_if_gateway(process_registry, session, session_key)
        logger.info("foreground command yielded to background as %s (pid %s)", session.id, session.pid)
        return {
            "output": output_so_far, "returncode": None, "yielded_session_id": session.id, "pid": session.pid,
        }
    return _handler


def _stamp_routing_if_gateway(process_registry, session, session_key) -> None:
    """Route the adopted session's completion like a normal notify_on_complete spawn."""
    from gateway.session_context import async_delivery_supported, get_session_env
    from agent.delegation_context import is_delegated_child_context
    from tools.process_registry_wait_policy import finite_turn_delivers_completions  # health: allow PLC0415 -- lazy like the gateway import above
    if finite_turn_delivers_completions():  # never true for a delegated child
        from gateway.session_finite import hold_for_finite_turn  # health: allow PLC0415 -- lazy like the gateway import above
        hold_for_finite_turn(session)  # the finite stop gate takes it (see _apply_async_support)
    elif is_delegated_child_context() or not async_delivery_supported():
        session.notify_on_complete = False
        return
    _stamp_gateway_routing(session, get_session_env)
    if session.watcher_platform:
        _register_completion_watcher(process_registry, session, session_key)
