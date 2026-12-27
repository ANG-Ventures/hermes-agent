#!/usr/bin/env python3
"""Terminal tool: run shell commands in the configured backend.

Backends (``TERMINAL_ENV``): local (default), docker, modal (direct or
managed gateway), daytona, vercel_sandbox, ssh, plus plugin-registered
backends (the ``singularity`` catalog plugin, ...). Handles background
processes, sandbox lifecycle (per-task cache, idle reaper, atexit teardown)
and sudo password plumbing.
Cloud-sandbox persistent filesystems preserve working state across sandbox
recreation but do NOT guarantee the same live sandbox or long-running
processes survive cleanup, idle reaping, or Hermes exit.

Companion modules (re-exported here, so ``tools.terminal_tool.<name>`` stays the
import/patch target): ``terminal_tool_config`` (TERMINAL_* reads, ``_quiet``),
``terminal_tool_backends`` (env builders + requirement checkers),
``terminal_tool_lifecycle`` (reaper/teardown/ensure_task_env),
``terminal_tool_sudo`` (sudo password + shell rewrites), ``terminal_tool_guards``
(pre-exec blocks), ``terminal_tool_background`` (background spawn),
``terminal_tool_result`` (foreground result post-processing).
"""

import json
import logging
import os
import posixpath
import time
import threading
import atexit
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Optional, Dict, Any, List

logger = logging.getLogger(__name__)


def _redact_terminal_error_text(value: Any) -> str:
    """Force-redact text before serializing a terminal error envelope."""
    from agent.redact import redact_sensitive_text

    return redact_sensitive_text("" if value is None else str(value), force=True)


from agent.deadline import WorkerNotStarted, run_bounded_sync
from agent.delegation_context import is_delegated_child_context
from tools.context import acting_for_tid
from tools.registry import tool_error
from tools.user_device.routes import machine_shell_chain
from terminal_backends.lifecycle import (
    _call_in_flight, _cleanup_inactive_envs, _create_configured_env,
    _evict_environment_for_task, cleanup_all_environments, drain_teardown_workers, ensure_task_env,
)
from terminal_backends.config import (
    _is_container_backend, _is_host_cwd, _is_mounted_host_cwd, _is_unusable_container_cwd,
    _is_windows_drive_path, _parse_env_var, _plugin_env_flag, _quiet, _safe_getcwd, _tenv, _tenv_bool,
    _in_sandbox_home, coerce_ssh_remote_cwd, home_profile_name, profile_container_key,
    translate_mounted_host_path,
)
from terminal_backends.docker_mount_guard import is_within_host_dir
from terminal_backends.backends import (
    _REQUIREMENT_CHECKERS, _VERCEL_SANDBOX_DEFAULT_CWD, _check_plugin_requirements,
    _record_unavailable_reason, bound_env_type, task_env_type, terminal_backend_unavailable_reason,
)
# display_hermes_home imported lazily at call site (stale-module safety during hermes update)
from tools.tool_backend_helpers import coerce_modal_mode, managed_nous_tools_enabled


def _safe_parse_import_env(name: str, default: Any, converter, type_label: str):
    """Parse a module-level numeric env var; a malformed value must never make
    the module unloadable at import time (CLI, ACP, tests, tool discovery)."""
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        return converter(raw)
    except (TypeError, ValueError):
        logger.warning(
            "Invalid value for %s: %r (expected %s). Falling back to %r.",
            name, raw, type_label, default,
        )
        return default


# Hard cap on foreground timeout. Set via ``terminal.max_foreground_timeout`` in config.yaml
# (bridged to TERMINAL_MAX_FOREGROUND_TIMEOUT for child processes). The module-level value is
# the IMPORT-time snapshot; read it through ``_foreground_max_timeout()``, never directly: the
# config→env bridge (_ensure_terminal_env_bridged) runs on first tool use — AFTER import — so a
# call site reading the constant pins the pre-bridge value and makes the config key inert (#577).
FOREGROUND_MAX_TIMEOUT = _safe_parse_import_env("TERMINAL_MAX_FOREGROUND_TIMEOUT", 600, int, "integer")


def _foreground_max_timeout() -> int:
    """Current foreground cap, re-read after the config→env bridge has run.

    ``TERMINAL_SCHEMA``'s cap-dependent text is re-rendered from this value by
    ``_refresh_terminal_schema_limits()`` at the end of the bridge, so the
    advertised cap and the enforced cap cannot drift apart.
    """
    return _safe_parse_import_env("TERMINAL_MAX_FOREGROUND_TIMEOUT", FOREGROUND_MAX_TIMEOUT, int, "integer")


# Foreground cap for turns delivered over a human MESSAGING channel (Discord,
# Telegram, Slack, ...). Set via ``terminal.gateway_max_foreground_timeout``
# (bridged to TERMINAL_GATEWAY_MAX_FOREGROUND_TIMEOUT). It can only LOWER the
# general cap, never raise it.
#
# Why a separate cap: while a foreground tool call runs, that chat session
# cannot answer new messages. On 2026-09-24 a profile with the general cap
# raised to 3600 s let the model run its own 60-minute ``for ... sleep 45``
# polling loops in the foreground, and the user sat unanswered for 20-30
# minutes across several Discord sessions. A CLI user can Ctrl-C; a chat user
# cannot, so the raised general cap stays valid for CLI/TUI/kanban while
# messaging turns keep a short one.
GATEWAY_FOREGROUND_MAX_TIMEOUT_DEFAULT = 600


def _is_messaging_gateway_turn() -> bool:
    """True when this call runs inside a human messaging-channel turn.

    Uses the session-context predicate the gateway already binds per turn
    (ContextVar, so concurrent sessions in one process never leak into each
    other). Cron jobs are excluded: they bind a platform for delivery routing
    but have no human waiting on the session.
    """
    try:
        from gateway.session_context import is_cron_session, session_is_messaging_surface

        return bool(session_is_messaging_surface()) and not is_cron_session()
    except Exception:
        return False


def _gateway_foreground_max_timeout() -> int:
    """Configured messaging-gateway foreground cap (re-read per call)."""
    return _safe_parse_import_env(
        "TERMINAL_GATEWAY_MAX_FOREGROUND_TIMEOUT", GATEWAY_FOREGROUND_MAX_TIMEOUT_DEFAULT, int, "integer")


def _executor_safe_foreground_timeout() -> "int | None":
    """Longest foreground wait that fits the tool executor's per-call deadline, or None when it is off.

    A foreground call that outlives that deadline (420 s by default) is abandoned by the executor: the
    model gets "Error executing tool 'terminal': timed out" and the output is lost (#939 follow-up).
    ``terminal`` is never parallel-safe, so the planner always runs it on the SEQUENTIAL executor:
    use ``timeouts.tools.sequential_call``, not the shorter of it and the concurrent batch bound.
    """
    from terminal_backends.process_registry_wait import _EXECUTOR_DEADLINE_MARGIN_S

    try:
        from agent.tool_executor import _resolve_sequential_tool_timeout

        deadline = _resolve_sequential_tool_timeout()
    except Exception:
        return None
    if not deadline:
        return None
    return max(1, int(deadline) - _EXECUTOR_DEADLINE_MARGIN_S)


def _human_wait_seconds() -> float:
    """This session's recorded human-approval wait, the counter the executor's deadline excludes."""
    try:
        from approval.human_wait import human_wait_seconds

        return human_wait_seconds()
    except Exception:
        return 0.0


def _effective_foreground_max_timeout() -> "tuple[int, bool]":
    """Return ``(cap, gateway_capped)`` for THIS call's session.

    ``gateway_capped`` is True when the messaging-gateway cap is the binding
    limit, so callers can explain why a timeout the schema allows in general
    is handled differently here.
    """
    cap = _foreground_max_timeout()
    safe = _executor_safe_foreground_timeout()
    if safe is not None:
        cap = min(cap, safe)
    if _is_messaging_gateway_turn():
        gw = _gateway_foreground_max_timeout()
        if 0 < gw < cap:
            return gw, True
    return cap, False


# Approval / sudo-prompt UI callbacks (CLI registers prompt_toolkit-aware
# ones). Thread-local so overlapping ACP sessions, each on its own executor
# thread, can't stomp on each other (GHSA-qg5c-hvr5-hjgr). Gateway mode
# resolves approvals via the per-session queue in approval.gate instead.
_callback_tls = threading.local()


def _get_sudo_password_callback():
    return getattr(_callback_tls, "sudo_password", None)


def _get_approval_callback():
    return getattr(_callback_tls, "approval", None)


def set_sudo_password_callback(cb):
    """Register the CLI's sudo password prompt callback (per-thread slot)."""
    _callback_tls.sudo_password = cb


def set_approval_callback(cb):
    """Register the dangerous-command approval prompt callback (per-thread slot)."""
    _callback_tls.approval = cb


def _current_session_key() -> str:
    """Active gateway/WebUI session key, or "" outside sessions (ContextVar with
    the ``get_session_env`` os.environ fallback for CLI/cron/tests)."""
    from gateway.session_context import get_session_env

    return get_session_env("HERMES_SESSION_KEY", "")


def _current_session_profile() -> str:
    """Active session's Hermes profile name, or "" (same lookup discipline as
    :func:`_current_session_key`)."""
    from gateway.session_context import get_session_env

    return get_session_env("HERMES_SESSION_PROFILE", "")


def _container_profile() -> str:
    """Profile whose persistent container a session-bound command uses: the bound home's profile when it is not
    the session's own (a profile-routed subagent runs in its target's home while the session, and the delivery
    identity HERMES_SESSION_PROFILE carries, stay the parent's; that target may be the launch profile, reached
    from a routed profile's chat), else the session's. A session with no profile name (a gateway launched as a
    named profile stamps none on its own chats) is the launch profile's, so it keys that profile by name, like
    the profile's Desktop sessions and its session-less work (:func:`_sessionless_container_key`)."""
    from hermes_constants import get_hermes_home_override, profile_name_for_home
    from terminal_backends.local import _is_routed_home

    override = get_hermes_home_override()
    session = _current_session_profile()
    bound = profile_name_for_home(override) if override else None
    if bound and (bound != session if session else (override is not None and _is_routed_home(override))):
        return bound
    return session or home_profile_name()


from approval.context import get_current_session_key
from gateway.session_context import get_session_env
from utils import is_truthy_value
from approval.detection.scan_limits import one_terminal_call
from approval.gate import (
    check_all_command_guards as _check_all_guards_impl,
    check_preconfirmed_command_guards as _check_preconfirmed_guards,
)


def _docker_has_host_access(config: dict[str, Any]) -> bool:
    """Return True when a Docker sandbox exposes host paths through bind mounts."""
    if config.get("env_type") != "docker":
        return False
    # With the flag on, a session's own workspace is bound at /workspace even when the launch dir
    # is not (a backend launched under /root has no config host_cwd): never assume an empty sandbox.
    if config.get("docker_mount_cwd_to_workspace"):
        return True
    return any(_docker_volume_uses_host_path(vol) for vol in config.get("docker_volumes", []))


def _check_all_guards(command: str, env_type: str,
                      has_host_access: bool = False) -> dict:
    """Delegate to the consolidated command guard with the CLI callback."""
    return _check_all_guards_impl(command, env_type,
                                  approval_callback=_get_approval_callback(),
                                  has_host_access=has_host_access)


from terminal_backends.environment import EnvironmentConnectionError


# Tool description for LLM
TERMINAL_TOOL_DESCRIPTION = """Execute shell commands. The host OS, shell, and terminal backend are stated in your environment section — write commands for THAT platform. Filesystem, working directory, and exported environment variables persist between calls: activate a virtualenv or export once per session.

Reserve terminal for builds, installs, git, processes, scripts, network, package managers. Output is auto-truncated with the full text saved to a file — never pipe through tail/head to shorten it.

Foreground (default): returns as soon as the command finishes; set timeout to the longest it may take.
Background: background=true returns a session_id, for servers and for jobs longer than the foreground max. Never use &, nohup, setsid or disown. Collect a bounded job with process_manage(action="wait", timeout=...) or process_manage(action="log"); check a server's readiness in a separate call.
Waiting: a single foreground sleep of up to 240 s is fine if you set a timeout longer than the sleep and within the foreground max. Never start a sleep with background=true, nor a sleep or polling loop, foreground or background: for a longer wait, check between single sleeps, or collect a bounded job with process_manage(action="wait").
Use 'workdir' for a per-command cwd, and trust the result's "cwd" field instead of prefixing every command with 'cd'."""

# Appended by tools.schemas._rewrite_terminal only when the session has the tools they name: a
# terminal-only session must not be told to avoid its only file route. Kept last in the description
# on purpose (live A/B: the same redirect near the top barely moved Opus off cat/grep).
TERMINAL_FILE_TOOLS_HINT = " Do not use it to read, search or edit text files (cat, head, tail, sed -n, grep, find, sed -i, echo >, heredocs): read_file, search_files, patch and write_file do that and are tracked"
TERMINAL_FILE_TOOL_NAMES = frozenset({"read_file", "search_files", "patch", "write_file"})
TERMINAL_EXECUTE_CODE_HINT = "; for several files or counts, call them in parallel or loop in execute_code"

# Environment lifecycle state.
_active_environments: dict[str, Any] = {}
_last_activity: dict[str, float] = {}
_env_lock = threading.Lock()
_creation_locks: dict[str, threading.Lock] = {}  # Per-task locks for sandbox creation
_creation_locks_lock = threading.Lock()  # Protects _creation_locks dict itself
_calls_in_flight: dict[str, int] = {}  # Foreground calls running per env key; the reaper skips these
_cleanup_thread = None
_cleanup_running = False

# Once-per-process guard for the docker orphan reaper.
_docker_orphan_reaper_ran = False
_docker_orphan_reaper_lock = threading.Lock()


def _maybe_reap_docker_orphans(container_config: dict[str, Any]) -> None:
    """Run the docker orphan reaper once per process, if enabled.

    Sweeps Exited containers labeled ``hermes-agent=1`` for the current
    profile — leftovers of Hermes processes that died without firing
    ``atexit`` (SIGKILL, OOM, closed terminal). Conservative: only containers
    older than ``2 × lifetime_seconds``, profile-scoped. Gates:
    ``terminal.docker_orphan_reaper: false`` (operator opt-out, e.g. several
    Hermes processes sharing a profile) and the once-per-interpreter flag so
    parallel subagent / RL-rollout calls don't re-sweep.
    """
    global _docker_orphan_reaper_ran
    if not container_config.get("docker_orphan_reaper", True):
        return
    if _docker_orphan_reaper_ran:  # double-checked locking
        return
    with _docker_orphan_reaper_lock:
        if _docker_orphan_reaper_ran:
            return
        _docker_orphan_reaper_ran = True

    # 2 × lifetime gives sibling processes a grace window; floor at 60s so
    # TERMINAL_LIFETIME_SECONDS=0 can't instant-reap a sibling's own setup.
    # container_config only carries container_* keys, so read the env var.
    try:
        lifetime = int(_tenv("TERMINAL_LIFETIME_SECONDS", "300"))
    except (TypeError, ValueError):
        lifetime = 300
    max_age = max(60, lifetime) * 2

    try:
        from terminal_backends.docker import reap_orphan_containers, _container_identity
    except ImportError:
        return
    # Never fail the env-creation path because of a janitor problem.
    with _quiet("Docker orphan reaper raised"):
        profile = _container_identity(container_config.get("docker_shared_container_key", ""))
        removed = reap_orphan_containers(max_age_seconds=max_age, profile_filter=profile)
        if removed:
            logger.info(
                "Docker orphan reaper removed %d stale container(s) for profile %s",
                removed, profile,
            )


# Per-task environment overrides (never exposed to the model). RL/benchmark
# envs and ACP register a custom image / cwd for a task_id BEFORE the agent
# loop; sandbox creation consults this first, then the TERMINAL_* env vars.
_task_env_overrides: dict[str, dict[str, Any]] = {}

# Per-session cwd records: the durable source of truth for "which directory
# is THIS session in". Keyed by the raw session/task key, NOT the collapsed
# container id — the env is shared across sessions, so cwd state stored on
# it is a global mutable timeshared between sessions (the wrong-worktree bug
# class). Written after every completed command and on cwd-override
# registration; readers resolve against it before any env-side cwd.
_session_cwd: dict[str, str] = {}
_session_cwd_lock = threading.Lock()

# Subagent → parent container aliasing. delegate_task children have their own
# task_id but must share the PARENT's container; under per-session isolation
# the collapse-to-"default" shortcut no longer provides that, so the spawn
# site registers an explicit alias.
_container_aliases: dict[str, str] = {}
_container_alias_lock = threading.Lock()


def session_cwd_key(task_id: Optional[str]) -> str:
    """The key the CALLING session's cwd record lives under, for a tool call carrying *task_id*.

    The session key bound to the turn when there is one: a gateway chat's key outlives the
    turn's ``task_id`` (the session id, which rotates), and the gateway saves and restores the
    record under it. Else the ``task_id`` (one-shot runs, sessions whose key is their task id).
    A task bound to the user's computer (``device``) is keyed by its own task id, always.
    A delegated child inherits its parent's session key (approvals, completion routing) but its
    directory is its own, and siblings share that key, so its record stays under its task id.
    So does a cron run's: one the model starts from a chat carries that chat's key (its
    approvals), not its directory.

    Only a tool's own lookup goes through here (:func:`tool_session_cwd`, the terminal's record):
    the accessors below act on exactly the key they are given, so code that names another
    session's record (a session move, a workspace unbind, a parent seeding its child) cannot
    reach the caller's.
    """
    if task_id and bound_env_type(resolve_task_overrides(task_id)):
        # A task bound to another machine (``device``: the user's computer) keeps its own record: the
        # session key is the agent machine's, and a ``cd`` there must never move this machine's cwd.
        chain = machine_shell_chain(task_id)
        return chain[0] if chain else task_id
    session_key = get_current_session_key(default="")
    if is_delegated_child_context() or _shell_state_chain(task_id) or is_truthy_value(get_session_env("HERMES_CRON_SESSION", "")):
        return task_id or session_key
    return session_key or task_id or ""


def tool_session_cwd(task_id: Optional[str]) -> Optional[str]:
    """Recorded cwd of the session making a tool call, or None: where its terminal's last ``cd``
    left it. Every tool that resolves a directory for the calling session reads it here, so a
    script and a relative file path follow the terminal."""
    return get_session_cwd(session_cwd_key(task_id))


def _cwd_record_key(session_key: Optional[str]) -> str:
    """Store key for a cwd record. A pool-placed delegate child (delegation.pool_placement) runs in its own
    remote workspace but inherits the parent's approval session key, so while its lease is bound every read
    and write goes to the lease's own key; otherwise sibling children share one record (live t_30537365)."""
    from tools.delegate_pool_placement import bound_env_key
    return _qualify_task_key(bound_env_key() or str(session_key or "default"))


def record_session_cwd(session_key: Optional[str], cwd: Optional[str]) -> None:
    """Record *cwd* as *session_key*'s working directory (after a completed
    command, or on workspace-override registration). None/empty keys collapse
    to ``"default"``; non-string / empty cwds are ignored. Keys are routed-profile
    qualified (:func:`_qualify_task_key`); the read/clear side qualifies identically."""
    if not isinstance(cwd, str) or not cwd.strip():
        return
    key = _cwd_record_key(session_key)
    with _session_cwd_lock:
        if _session_cwd.get(key) != cwd:
            _session_cwd[key] = cwd


def get_session_cwd(session_key: Optional[str]) -> Optional[str]:
    """Recorded cwd for *session_key*, or None. No fallback chain on purpose:
    callers decide what an absent record means. None/empty keys read ``"default"``."""
    key = _cwd_record_key(session_key)
    with _session_cwd_lock:
        return _session_cwd.get(key)


def clear_session_cwd(session_key: str) -> None:
    """Drop a session's cwd record (session teardown)."""
    with _session_cwd_lock:
        _session_cwd.pop(_qualify_task_key(session_key), None)


# GIT_* repository variables (GIT_DIR, GIT_WORK_TREE, ...) set in an ENVIRONMENT's shell when a command
# finished, as the shell itself reported them on the cwd marker line (card t_20695198). The state belongs
# to the environment, not the session: its snapshot is re-dumped after every command and sourced by the
# next command of ANY session on it, so the record is keyed by environment (``env_git_id``) and a session
# reads the record of the environment it would run in NOW (``current_env_git_id``). Each report carries
# the environment's command counter; an older report that finalizes late can only ADD set names, never
# clear a newer report's (Prism 917169c9298d / 0d61df4027d6 / 7fc5cadf95a1 / d88ecfb9edb5).
_env_git_env: dict[str, tuple[int, dict[str, bool]]] = {}
# Environments whose last report could not be trusted (forged / suppressed marker, Prism 36b227820e17 /
# 33d27ec2d4e3): env id -> monotonic time the UNKNOWN report finalized. While present the record reads as
# None (the payload omits ``session_git_env`` and the hook falls back to its text taint). Only a valid report
# from a command that STARTED after that time clears it; an older command finalizing late cannot.
_env_git_unknown: dict[str, float] = {}


def env_git_id(env: Any, shell: Optional[str] = None) -> Optional[str]:
    """Stable record key for *env*'s shell (its snapshot id), or None for no env. A delegated child's
    shell (*shell*, default the active shell scope) has its own snapshot and so its own record (t_09df9eb7)."""
    if env is None:
        return None
    from terminal_backends.environment import current_shell_scope_key
    shell_id = getattr(env, "_session_id", None)
    base = f"env:{shell_id}" if shell_id else f"env-obj:{id(env)}"
    shell = current_shell_scope_key() if shell is None else shell
    return f"{base}|shell:{shell}" if shell else base


# The config-selecting names' ``{name: changed since session start}`` (card t_ad553a56) ride in the same record
# under this key prefix, so they share its ordering, OR-merge (a change can only be added by an unordered
# report) and UNKNOWN handling. ``cfg:?`` = the report could not say (no baseline, malformed, uncomputable).
_GIT_CFG_KEY = "cfg:"


def record_session_git_env(env_id: Optional[str], git_env: Optional[dict[str, bool]],
                           seq: Optional[int] = None, *, unknown: bool = False,
                           started: Optional[float] = None, cfg_changed: Optional[dict[str, bool]] = None) -> None:
    """Record *git_env* (``{name: set}``) reported at command *seq* as environment *env_id*'s state.
    A report with ``seq`` above the stored one replaces it; any other report (equal, older, or without a
    seq) is OR-merged, so it can mark a name set but never clear one. A non-dict (a killed command emitted
    no marker) or a missing env id changes nothing.

    ``unknown=True`` (the command's report could not be trusted) makes the environment's state UNKNOWN
    until a valid report from a command whose ``started`` (``time.monotonic()``) is after this call.

    *cfg_changed* (``{name: changed}`` of the config-selecting names) is recorded with it; a report without
    one records ``{"?": True}`` (UNKNOWN for those names)."""
    if not env_id:
        return
    if unknown:
        with _session_cwd_lock:
            _env_git_unknown[env_id] = time.monotonic()
        return
    if not isinstance(git_env, dict):
        return
    snapshot = {str(name): bool(value) for name, value in git_env.items() if not str(name).startswith(_GIT_CFG_KEY)}
    cfg = cfg_changed if isinstance(cfg_changed, dict) and cfg_changed else {"?": True}
    snapshot.update({f"{_GIT_CFG_KEY}{name}": bool(value) for name, value in cfg.items()})
    order = seq if isinstance(seq, int) and not isinstance(seq, bool) else -1
    with _session_cwd_lock:
        unknown_at = _env_git_unknown.get(env_id)
        if unknown_at is not None:
            if not isinstance(started, (int, float)) or started <= unknown_at:
                return
            del _env_git_unknown[env_id]
            _env_git_env.pop(env_id, None)
        prev = _env_git_env.get(env_id)
        if prev is None or order > prev[0]:
            _env_git_env[env_id] = (order, snapshot)
        else:
            merged = {name: prev[1].get(name, False) or snapshot.get(name, False)
                      for name in {*prev[1], *snapshot}}
            _env_git_env[env_id] = (prev[0], merged)


def get_session_git_env(env_id: Optional[str]) -> Optional[dict[str, bool]]:
    """Copy of environment *env_id*'s recorded GIT_* state, or None when nothing is recorded or the
    state is UNKNOWN."""
    if not env_id:
        return None
    with _session_cwd_lock:
        if env_id in _env_git_unknown:
            return None
        recorded = _env_git_env.get(env_id)
        if recorded is None:
            return None
        return {name: value for name, value in recorded[1].items() if not name.startswith(_GIT_CFG_KEY)}


def get_session_git_cfg(env_id: Optional[str]) -> Optional[dict[str, bool]]:
    """``{name: changed since session start}`` of environment *env_id*'s config-selecting git names (card
    t_ad553a56), or None when nothing is recorded, the state is UNKNOWN, or the last report could not say."""
    if not env_id:
        return None
    with _session_cwd_lock:
        if env_id in _env_git_unknown or env_id not in _env_git_env:
            return None
        cfg = {name[len(_GIT_CFG_KEY):]: value for name, value in _env_git_env[env_id][1].items()
               if name.startswith(_GIT_CFG_KEY)}
    return None if not cfg or cfg.get("?") else cfg


def current_env_git_id(task_id: Optional[str]) -> Optional[str]:
    """``env_git_id`` of the cached environment a terminal call with *task_id* would run in now (same
    lookup as ``_acquire_env``), or None when there is none yet or the key cannot be resolved."""
    try:
        eff = _resolve_container_task_id(task_id)
    except Exception:
        return None
    with _env_lock:
        env = _active_environments.get(eff) or (_active_environments.get(task_id) if task_id else None)
    if env is None:
        return None
    # The shell this call runs in, as the wrapper seeds it: the child's own record, else its seed's, else the env's.
    ids = [env_git_id(env, shell) for shell in (*_shell_state_chain(task_id), "")]
    with _session_cwd_lock:
        return next((i for i in ids if i in _env_git_env or i in _env_git_unknown), ids[0])


def _sanitize_cwd_for_live_env(env: Any, new_cwd: str) -> Optional[str]:
    """Cwd to write into a LIVE cached env, or None to leave it untouched.

    On container backends a raw host path (a desktop/TUI session registering its
    workspace, e.g. ``C:\\Users\\me`` or ``/Users/me/workspace``) cannot be the
    in-sandbox workdir: every file-tools ``_exec`` wrapper does
    ``builtin cd -- <env.cwd> || exit 126``, so a host cwd poisons all later
    file operations with an unrelated ``cd:`` error. Prefix-shaped host paths
    are already rejected on the creation paths. This write classifies the
    directory mounted at ``/workspace`` as unusable before that prefix
    heuristic, then remaps the match (or a child of it) to its container mount
    instead of storing the host path. SSH maps the Hermes subprocess home onto
    the peer's home, as environment creation already does. Other backends apply
    the override verbatim (ACP project-root switching must keep working).
    """
    env_type = getattr(env, "env_type", None)
    new_cwd = coerce_ssh_remote_cwd(new_cwd, env_type)
    if not env_type or not _is_container_backend(env_type):
        return new_cwd
    if _under_refused_host_cwd(new_cwd, env):
        # The Docker backend declined to bind this host dir: nothing under it is visible in the
        # container, and /srv-style paths miss the host-prefix heuristic below.
        return None
    host_mount = getattr(env, "host_cwd", None)
    mounted = host_mount if isinstance(host_mount, str) and host_mount else None
    # Mount equality before the prefix heuristic. /mnt and /srv are absolute,
    # so the heuristic alone would write the host path through as env.cwd and
    # every later file-tools exec would `cd` to it (exit 126).
    if not _is_unusable_container_cwd(new_cwd, mounted_host=mounted):
        return new_cwd
    if mounted:
        # The bind may sit at a fallback mount when /workspace is claimed.
        container_mount = getattr(env, "host_cwd_mount", None) or "/workspace"
        if _is_mounted_host_cwd(new_cwd, mounted):
            return container_mount
        translated = translate_mounted_host_path(new_cwd, mounted, container_mount)
        if translated:
            return translated
    return None


def register_task_env_overrides(task_id: str, overrides: dict[str, Any]):
    """Register per-task sandbox overrides (``docker_image``/``modal_image``/
    ``daytona_image`` or a plugin backend's ``<backend>_image``, ``env_type``,
    ``cwd``) before the agent loop runs.

    A ``cwd`` override takes effect immediately: it becomes the session's
    recorded cwd (until a ``cd`` changes it) and any live env's cwd is updated
    too, so env-side seeding stays consistent (ACP switching project root
    mid-session via ``session/load``). The session record keeps the RAW path
    (host workspaces are tracked there on purpose); only the live-env write is
    sanitized, since a host cwd can never be a container workdir.

    ``host_workspace`` is host-side only: a Desktop session's own folder when its ``cwd`` is left
    empty because an unmounted Docker sandbox cannot see it (project tools read it; the terminal
    never does).

    Keyed like ``_session_cwd`` — routed-profile qualified (:func:`_qualify_task_key`) — so two
    profiles registering the same task id never read each other's image/cwd (#123989).
    """
    _task_env_overrides[_qualify_task_key(task_id)] = overrides

    new_cwd = overrides.get("cwd")
    if isinstance(new_cwd, str) and new_cwd.strip():
        record_session_cwd(task_id, new_cwd)
        # Live env may be cached under the raw task_id (per-session surfaces)
        # or the collapsed container id (isolation-keyed rollouts); try both so
        # a CWD-only override (which collapses to "default") still finds it.
        from terminal_backends.hosted_scope import hosted_scope
        container_id = _resolve_container_task_id(task_id)
        with _env_lock:
            # A hosted scope's only environment is its sandbox; a raw task id may name anyone's.
            env = (_active_environments.get(container_id) if hosted_scope() is not None
                   else _active_environments.get(task_id) or _active_environments.get(container_id))
        if env is not None and getattr(env, "cwd", None) is not None:
            sanitized = _sanitize_cwd_for_live_env(env, new_cwd)
            if sanitized is not None:
                env.cwd = sanitized


def clear_task_env_overrides(task_id: str):
    """Drop a task's overrides, cwd record and container alias (rollout cleanup)."""
    overrides = _task_env_overrides.pop(_qualify_task_key(task_id), {})
    for key in overrides.get("ssh_child_cwds", ()):
        clear_session_cwd(key)
    clear_session_cwd(task_id)
    with _container_alias_lock:
        _container_aliases.pop(task_id, None)


def register_container_alias(child_task_id: str, parent_task_id: Optional[str]) -> None:
    """Make *child_task_id* resolve to *parent_task_id*'s container (called at
    delegate_task spawn). A missing parent id aliases to ``"default"``."""
    if not child_task_id:
        return
    with _container_alias_lock:
        _container_aliases[child_task_id] = str(parent_task_id or "default")


def release_delegate_shell_scope(task_id: Optional[str]) -> None:
    """A delegated child's run ended: drop its own snapshot from the environment it shared with its parent, so
    a long-lived environment does not keep one file per child until cleanup() (t_c14301d5). Never raises."""
    try:
        chain = _shell_state_chain(task_id)
        if not chain:
            return
        eff = _resolve_container_task_id(task_id)
        with _env_lock:
            env = _active_environments.get(eff) or _active_environments.get(task_id)
        release = getattr(env, "release_shell_scope", None)
        if release is not None:
            release(chain[0])
    except Exception:
        logger.debug("release_delegate_shell_scope(%s) failed", task_id, exc_info=True)


def _resolve_container_alias(task_id: str) -> str:
    """Follow the child→parent alias chain (cycle-safe) for *task_id*."""
    seen = set()
    key = task_id
    with _container_alias_lock:
        while key in _container_aliases and key not in seen:
            seen.add(key)
            key = _container_aliases[key]
    return key


def _shell_state_chain(task_id: Optional[str]) -> tuple[str, ...]:
    """*task_id* plus its aliased ancestors, root excluded: a delegated child reads and
    writes its own shell snapshot, seeded from the nearest ancestor's (the root's is the
    environment's own). Empty for a task with no alias (#84536), and for a pool-placed child,
    which has an environment of its own. Execution, the guards, the pre-tool hook payload and the
    GIT_* record all ask this one question (t_09df9eb7)."""
    if bound := machine_shell_chain(task_id):
        return bound
    from tools.delegate_pool_placement import bound_env_key
    if bound_env_key():
        return ()
    chain: list[str] = []
    key = task_id
    with _container_alias_lock:
        while key and key in _container_aliases and key not in chain:
            chain.append(key)
            key = _container_aliases[key]
    return tuple(chain)


def _is_isolation_override_key(key: str) -> bool:
    """An image (``docker_image``, a plugin backend's ``<backend>_image``) or ``env_type`` override."""
    return key == "env_type" or key.endswith("_image")


def _has_isolation_overrides(task_id: Optional[str]) -> bool:
    """True when *task_id* registered image/env_type overrides — the single
    "isolated RL/benchmark rollout" predicate shared by key resolution and
    container creation so the two can't drift."""
    overrides = _task_env_overrides.get(_qualify_task_key(task_id)) if task_id else None
    return bool(overrides and any(_is_isolation_override_key(str(key)) for key in overrides))


@dataclass(frozen=True)
class _SessionScope:
    """Backend identity + scoping predicates for one call, read once.

    ``env_type`` is the scope-aware TERMINAL_ENV; ``persistent`` is
    ``TERMINAL_CONTAINER_PERSISTENT``. Derived predicates:

    * ``session_isolated`` — non-persistent sandboxes get per-session identities:
      ``container_persistent: false`` means state must not survive or be shared
      across sessions, so one shared sandbox contradicts it. Docker, plus plugin
      backends declaring ``session_isolated_when_nonpersistent`` (sandboxes resumed
      by name, where a shared deterministic name would let two ephemeral runs
      attach one VM and delete it under each other).
    * ``docker_session_isolated`` — docker-only view: the workspace mount and
      session-scoped teardown paths must not fire for other backends.
    * ``docker_profile_scoped`` — docker + ``container_persistent: true``: ONE
      long-lived container per profile shared by every session (CLI, gateway,
      WebUI). The session-key fallback in :func:`_resolve_container_task_id` stops
      cross-profile SSH reuse; ungated it fragmented persistent Docker into one
      container per gateway session, so this restores profile scoping for exactly
      this backend/mode.
    """
    env_type: str
    persistent: bool

    @property
    def session_isolated(self) -> bool:
        if self.env_type != "docker" and not _plugin_env_flag(
            self.env_type, "session_isolated_when_nonpersistent"
        ):
            return False
        return not self.persistent

    @property
    def docker_session_isolated(self) -> bool:
        return self.env_type == "docker" and self.session_isolated

    @property
    def docker_profile_scoped(self) -> bool:
        return self.env_type == "docker" and self.persistent


def _session_scope() -> _SessionScope:
    """Bridge config → env once, then snapshot the backend scope for this call."""
    _ensure_terminal_env_bridged()
    return _SessionScope(
        env_type=_tenv("TERMINAL_ENV", "local"),
        persistent=_tenv_bool("TERMINAL_CONTAINER_PERSISTENT", "true"),
    )


def _docker_session_isolation_enabled() -> bool:
    """See :attr:`_SessionScope.docker_session_isolated` (used by the docker builder)."""
    return _session_scope().docker_session_isolated


def _routed_home_task_key(profile_scoped: bool) -> Optional[str]:
    """Key for a session-less task serving a routed (non-launch) profile home, else None.

    A multiplexed host runs every profile's cron jobs without a session key; collapsing them all onto
    ``"default"`` made profile B's cron tool calls reuse the environment the launch profile's job
    created (its ``.env`` residue, its bridged ``TERMINAL_*``, its shell), so B ran with A's settings.
    Persistent Docker keys the profile name exactly like B's session-bound work, so B keeps ONE
    container instead of a second one per home path.
    """
    from hermes_constants import get_hermes_home_override, profile_name_for_home
    from terminal_backends.local import _is_routed_home

    override = get_hermes_home_override()
    if not override or not _is_routed_home(override):
        return None
    profile = profile_name_for_home(override) if profile_scoped else None
    if profile:
        return profile_container_key(profile)
    try:
        return f"home:{os.path.realpath(override)}"
    except OSError:
        return f"home:{override}"


def _sessionless_container_key(profile_scoped: bool) -> str:
    """Container key when no session is bound (CLI, cron, kanban dispatcher workers).

    A routed home override keeps its existing key. Persistent Docker whose
    process home is a named profile reuses ``profile:<name>`` — the same key
    session-bound work of that profile uses. Dispatcher workers set
    ``HERMES_HOME`` and clear session vars, so they are not a routed override;
    without this they collapsed onto ``default`` and missed the profile sandbox.
    The default profile, non-persistent backends, and a home outside the Hermes
    root stay ``default`` (:func:`~terminal_backends.config.home_profile_name` names the profile).
    """
    routed = _routed_home_task_key(profile_scoped)
    if routed:
        return routed
    return profile_container_key(home_profile_name()) if profile_scoped else "default"


def _qualify_task_key(key: str) -> str:
    """Prefix a session-derived key with the routed profile/home, or return it unchanged.

    A multiplexed host serves every profile in one process, and session ids are not
    profile-unique (a header-less API client's ``api-<digest>`` fingerprint, a DM chat id
    shared by two bots), so raw session keys in ``_active_environments`` / ``_session_cwd``
    would hand profile B the sandbox and cwd profile A created (#123989). Persistent Docker
    already keys the profile (branches 3/4); this covers the per-session keys. A hosted scope
    qualifies with its sandbox key, so two agents' identical task ids never share a record. CLI and
    single-profile gateways (no routed home) keep the historical raw key.
    """
    from terminal_backends.hosted_scope import current_sandbox_key
    scope = current_sandbox_key() or _routed_home_task_key(profile_scoped=True)
    return f"{scope}:{key}" if scope else key


def _resolve_container_task_id(task_id: Optional[str]) -> str:
    """Map a tool-call ``task_id`` to the ``_active_environments`` key. Order matters —
    earlier branches are authoritative where they apply:

    1. Image/``env_type`` overrides (RL/benchmark rollouts) key their own sandbox;
       CWD-only overrides (ACP workspace tracking) are NOT isolation signals.
    2. Per-session isolation (docker + ``container_persistent: false``): each
       session's task_id is its own key (a fresh chat gets a fresh sandbox with only
       ITS mounts); delegate_task children follow the alias registry to the parent.
       Routed profiles qualify the key (:func:`_qualify_task_key`, #123989).
    3. Session key present (WebUI per-session, gateway per-message): persistent
       Docker is PROFILE-scoped — ``shared:<key>`` opt-in, else ``profile:<name>``
       (a session naming no profile takes the process home's), with the default
       profile staying literally ``"default"`` so CLI and
       default-profile gateway sessions share ONE container; other backends key
       ``session:<key>`` so switching profiles can't reuse another profile's
       SSHEnvironment on the wrong host.
    4. No session key (CLI, cron, kanban workers): ``shared:<key>`` when opted in
       (else a CLI run of a keyed profile would split from its gateway sessions); a
       routed multiplexed profile keys its own home; persistent Docker on a
       named-profile process reuses ``profile:<name>`` (same sandbox as that
       profile's session-bound work); else ``"default"``.

    A hosted scope overrides all four: its key is the agent's sandbox identity
    (``terminal_backends.hosted_scope``), whatever task id the call carries.
    """
    from terminal_backends.hosted_scope import current_sandbox_key
    hosted_key = current_sandbox_key()
    if hosted_key:
        return hosted_key
    # A pool-placed delegate child (delegation.pool_placement) owns its own remote env, bound only inside its
    # own turn: it must never share the parent's ``session:<key>`` env, nor the parent its.
    from tools.delegate_pool_placement import bound_env_key
    pool_key = bound_env_key()
    if pool_key:
        return pool_key
    if task_id and _has_isolation_overrides(task_id):
        return _qualify_task_key(task_id)
    scope = _session_scope()
    if task_id and scope.session_isolated:
        return _qualify_task_key(_resolve_container_alias(task_id))
    # Per-session isolation: when a session key is present (the WebUI streaming layer sets it per-session,
    # the gateway per-message via contextvars), scope the container to it so switching profiles can't reuse
    # a previous profile's SSHEnvironment and silently run commands on the wrong remote host. Subagents
    # inherit the same session key, so they still collapse onto the parent's container (the #16177
    # shared-container intent). CLI mode has no session key. A named-profile process
    # under persistent Docker reuses ``profile:<name>`` (:func:`_sessionless_container_key`);
    # the default profile still falls through to "default". See commit e00f940a9. This runs *after* the isolation-override and
    # docker/container_persistent branches above: those paths already key containers per task_id, so they
    # stay authoritative where they apply and this only covers the cases that would otherwise collapse to
    # the shared "default" key (notably SSH).
    session_key = _current_session_key()
    shared = _tenv("TERMINAL_DOCKER_SHARED_CONTAINER_KEY", "").strip() if scope.docker_profile_scoped else ""
    if shared:
        # Explicit opt-in: trusted profiles configuring the same terminal.docker_shared_container_key share
        # ONE container/cache slot (and sandbox dir) regardless of profile name (#84671).
        return f"shared:{shared}"
    if not session_key:
        return _sessionless_container_key(scope.docker_profile_scoped)
    if not scope.docker_profile_scoped:
        return _qualify_task_key(f"session:{session_key}")
    return _workspace_container_key(profile_container_key(_container_profile()), task_id)


def workspace_key_for(cwd: str) -> str:
    """The ``:ws:`` digest of a host workspace: computed ONCE when the session binds it
    (``gateway.session_policy.bind_turn_workspace``), so container keying never depends on live
    filesystem state at lookup time."""
    import hashlib
    resolved = os.path.realpath(os.path.expanduser(cwd))
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]


def _workspace_container_key(base: str, task_id: Optional[str]) -> str:
    """Persistent Docker key for a session that registered a workspace: one container per
    (profile, workspace), not per profile (#140665).

    A gateway-owned CLI/Desktop session registers its client cwd as a ``cwd_source: "session"``
    override (``gateway.session_policy.bind_turn_workspace``). Keyed by profile alone, every
    concurrent session shared the container bound to whichever workspace created it first; sessions
    in the same folder still share one. Sessions with no registered workspace keep the profile key,
    and so does every session while ``docker_mount_cwd_to_workspace`` is off: nothing is bound into
    the container then, so a workspace must not split the profile's sandbox from its CLI files.

    Idempotent: an already-resolved ``<base>:ws:<digest>`` key maps to itself (``ensure_task_env``
    hands the resolved key to ``get_active_env``, which resolves again). A ``delegate_task`` child has
    only a container alias to its parent (``register_container_alias``), so the alias chain is
    followed: the child runs in its parent's workspace container, never the profile's.
    Reads the raw table (not :func:`resolve_task_overrides`, which calls back into key resolution).
    """
    if not task_id:
        return base
    if task_id.startswith(f"{base}:ws:"):
        return task_id
    # Without the cwd mount nothing is bound into the container: a registered workspace (a
    # Desktop session's folder) must not split the profile's sandbox from its CLI files.
    if not _tenv_bool("TERMINAL_DOCKER_MOUNT_CWD_TO_WORKSPACE", "false"):
        return base
    for key in dict.fromkeys((task_id, _resolve_container_alias(task_id))):
        overrides = _task_env_overrides.get(_qualify_task_key(key))
        if not overrides or overrides.get("cwd_source") != "session":
            continue
        digest = overrides.get("workspace_key")
        cwd = overrides.get("cwd")
        if not digest and isinstance(cwd, str) and cwd.strip() and "\0" not in cwd:
            digest = workspace_key_for(cwd)
        if digest:
            return f"{base}:ws:{digest}"
    return base


def resolve_task_overrides(task_id: Optional[str]) -> dict[str, Any]:
    """Return the env overrides for *task_id*, raw key first then collapsed.

    ``register_task_env_overrides`` writes under the *raw* task/session id, but
    a CWD-only override collapses (:func:`_resolve_container_task_id`) to the
    shared ``"default"`` container. Callers must therefore read the raw id
    FIRST and only fall back to the collapsed container id, or the originating
    session's override is silently dropped. Single source of that lookup so
    the terminal and file layers can't drift apart.
    """
    from terminal_backends.hosted_scope import hosted_scope
    raw = task_id or "default"
    if hosted_scope() is not None:
        # The collapsed id is the agent's bare sandbox key, which only an unscoped registration
        # could have written: a hosted agent reads only overrides registered under its own scope.
        return _task_env_overrides.get(_qualify_task_key(raw)) or {}
    return (
        _task_env_overrides.get(_qualify_task_key(raw))
        or _task_env_overrides.get(_resolve_container_task_id(raw))
        or {}
    )


# Backends that take an image, keyed to the override/config key carrying it.
_IMAGE_KEY_BY_BACKEND = {
    "docker": "docker_image",
    "modal": "modal_image",
    "daytona": "daytona_image",
}


def _select_image(env_type: str, overrides: dict[str, Any], config: dict[str, Any]) -> str:
    """Image for *env_type*: per-task override first, then config; "" for imageless backends. A plugin
    backend gets only its per-task ``<backend>_image`` override (batch runs register one); otherwise it
    reads its own image setting."""
    key = _IMAGE_KEY_BY_BACKEND.get(env_type)
    if key is None:
        return overrides.get(f"{env_type}_image") or ""
    return overrides.get(key) or config[key]


def _task_backends(env_type: str, overrides: dict[str, Any]) -> frozenset[str]:
    """Backends a cached env may run on for a call planned on *env_type*: that one, plus an
    ``env_type`` the task registered for itself (an RL/benchmark rollout's own sandbox)."""
    declared = overrides.get("env_type")
    return frozenset({env_type, declared} if isinstance(declared, str) and declared else {env_type})


def _planned_backends(task_id: Optional[str]) -> frozenset[str]:
    """:func:`_task_backends` for *task_id* under the terminal policy bound for this call."""
    overrides = resolve_task_overrides(task_id)
    return _task_backends(task_env_type(_get_env_config(), overrides), overrides)


def _cached_env_on_backend(key: Optional[str], backends: frozenset[str]) -> Any:
    """The env cached under *key* when it runs on one of *backends*, else None. Caller holds
    ``_env_lock``.

    The cache key comes from the session/profile context while the backend comes from the
    terminal policy bound for the call, so an env created under one policy can sit under the key
    another policy resolves to (a local env under a key an ssh-configured profile also maps to).
    Such an env is never handed out: the caller creates the planned backend's env and stores it
    under the key. The displaced env is not torn down here, as a caller already holding it may
    still be running in it; it is cleaned up when its last reference goes
    (``BaseEnvironment.__del__``). An env without a ``str`` ``env_type`` tag (a ``__slots__``
    plugin provider) cannot be compared and is reused as before.
    """
    env = _active_environments.get(key) if key else None
    tag = getattr(env, "env_type", None)
    if key and isinstance(tag, str) and tag not in backends:
        logger.info("Not reusing the %s environment cached under %s: this call resolves to %s",
                    tag, key[:16], "/".join(sorted(backends)))
        return None
    return env


def _lookup_active_env(effective_task_id: str, task_id: Optional[str], backends: frozenset[str]):
    """Return the cached env on one of *backends* for the collapsed id, else for the raw task_id,
    else None.

    Caller holds ``_env_lock``. Per-session surfaces (ACP/gateway/dashboard)
    with a CWD-only override collapse to ``"default"`` for container sharing,
    yet an env may already be cached under the originating task_id; honor it
    instead of spawning a duplicate. Refreshes ``_last_activity`` on a hit. A hosted scope reads
    only its sandbox key and is refused anything but its own sandbox there. An env on another
    backend is passed over (:func:`_cached_env_on_backend`).
    """
    from terminal_backends.hosted_scope import admit_env, hosted_scope
    for key in (effective_task_id, task_id) if hosted_scope() is None else (effective_task_id,):
        env = _cached_env_on_backend(key, backends)
        if key and env is not None:
            _last_activity[key] = time.time()
            return admit_env(env)
    return None


def _session_workspace_mount_source(task_id: Optional[str]) -> Optional[str]:
    """The host directory THIS session chose as its workspace, or None.

    The workspace picker records the user's choice as a ``cwd`` override tagged
    ``cwd_source: "session"``. A ``"process"``-tagged override is a launch artifact
    (a ``TERMINAL_CWD``/``terminal.cwd`` fallback that outlives the session that set
    it), never a workspace the user picked. Untagged overrides (ACP ``session/load``
    project-root switching, RL/benchmark envs) are the session's own, matching the
    rule the isolation branch already applies.
    """
    overrides = resolve_task_overrides(task_id)
    candidate = overrides.get("cwd")
    if overrides.get("cwd_source") == "process" or not isinstance(candidate, str) or not candidate.strip():
        return None
    candidate = os.path.abspath(os.path.expanduser(candidate))
    # Must exist on the host and not already be an in-container path.
    if not os.path.isdir(candidate) or any(
            candidate == root or candidate.startswith(root + "/") for root in ("/workspace", "/root")):
        return None
    return candidate


def _resolve_task_host_cwd(config: dict[str, Any], task_id: Optional[str]) -> Optional[str]:
    """Host directory to bind-mount at ``/workspace`` for *task_id*'s container.

    Single owner of the cwd-mount policy for every creation site. Shared-
    container mode: the ``TERMINAL_CWD``-derived ``config["host_cwd"]``, unless the
    container is keyed to the session's own workspace (below). Per-session isolation
    (docker + ``container_persistent: false``): only the SESSION's own registered
    workspace may mount — the process env var is a launch artifact that outlives
    the session that set it, so deriving a fresh session's mount from it would
    leak the previous session's directory.
    Overrides tagged ``cwd_source: "process"`` are refused for the same reason;
    ``cwd_source: "session"`` or untagged (ACP/RL) overrides mount.

    Shared mode keys a session that registered a workspace to its own ``:ws:<digest>``
    container (:func:`_workspace_container_key`); that container must bind the workspace it
    is keyed to, not the backend process cwd (a desktop backend launched from ``$HOME``
    bound the whole home, ``~/.ssh`` included). Any other shared key is reused by every
    session landing on it, so it keeps the process cwd.

    A Windows drive path is not a mount source while the cwd-to-/workspace flag
    is off. A raw host override must stay out of ``docker run -w`` and fall
    back to the sanitized config cwd. The Windows bind, including when
    ``/workspace`` is already claimed, is the volume mount, not this override.
    """
    if config.get("env_type") != "docker" or not config.get("docker_mount_cwd_to_workspace"):
        return None
    # Top-level CLI parent ("default") is a single-session process — legacy behavior.
    if not _docker_session_isolation_enabled() or _resolve_container_task_id(task_id) == "default":
        # A shared container is reused by every session resolving to its key: bind a session's
        # workspace only into the container keyed to that workspace (a delegate child resolves
        # its parent's), or a sibling session in another folder would be handed this one's files.
        # Match the exact shape _workspace_container_key derives: an operator's shared key may
        # contain ":ws:" too, and stays a shared container keeping the launch dir.
        key = _resolve_container_task_id(task_id)
        workspace_prefix = f"{profile_container_key(_container_profile())}:ws:"
        for owner in dict.fromkeys((task_id, _resolve_container_alias(task_id) if task_id else None)):
            source = _session_workspace_mount_source(owner)
            if source and key == workspace_prefix + workspace_key_for(source):
                return source
        # A workspace-keyed container whose workspace is refused (deleted, in-container path)
        # mounts nothing: the launch dir is exactly what it must never get.
        if key.startswith(workspace_prefix):
            return None
        return config.get("host_cwd")
    return _session_workspace_mount_source(task_id)


# One-shot guard for the config-fallback bridge: after the first attempt
# either TERMINAL_ENV is set or the import failed, so retrying is wasted work.
_terminal_config_bridge_attempted = False


def _ensure_terminal_env_bridged() -> None:
    """Backfill TERMINAL_* env vars from config.yaml when no launcher did.

    CLI, gateway and TUI/dashboard PTY launches bridge ``terminal.*`` into env vars
    at startup; processes that skip those paths (``hermes serve``, Desktop
    in-process agents, desktop cron ticker, ACP) would otherwise fall back to the
    local backend even when config selects docker — running on the host the user
    meant to sandbox. Explicit keys in the ``terminal`` section override matching
    env values (possibly stale from ``hermes setup``); env values for omitted keys
    are preserved. Without a terminal section an existing TERMINAL_ENV is kept and
    defaults are backfilled only when none is set. A per-turn terminal scope
    suppresses the bridge entirely: writing scope values into the process-global
    env would re-create the first-writer-wins cross-profile leak the scope fixes.

    Ambient ``os.environ`` is the *launch* profile's authority only. Under a
    context-local ``HERMES_HOME`` override (multiplexed dashboard / gateway
    secondary profile), this bridge is a no-op — otherwise the first unscoped
    call under that override would latch the secondary profile's ``terminal.*``
    into process-global env and poison later unscoped launch-profile turns
    (#107422 residual of #68559). Routed profiles must bind a terminal scope
    instead (same rule as ``env_loader._reapply_terminal_config_bridge``).

    terminal_tool reads ALL terminal settings from os.environ (TERMINAL_*). See #61115, #65696.
    """
    from terminal_backends.terminal_scope import get_terminal_scope

    if get_terminal_scope() is not None:
        return
    # Never write a secondary profile's terminal.* into process-global env.
    from hermes_constants import get_hermes_home_override

    if get_hermes_home_override() is not None:
        return
    global _terminal_config_bridge_attempted
    if _terminal_config_bridge_attempted:
        return
    _terminal_config_bridge_attempted = True
    try:
        # Never let a config problem take the terminal tool down.
        with _quiet("terminal config → env fallback bridge failed"):
            from hermes_cli.config import apply_terminal_config_to_env, read_raw_config

            raw_config = read_raw_config()
            if isinstance(raw_config.get("terminal"), dict):
                apply_terminal_config_to_env(env=None, override=True)
            elif "TERMINAL_ENV" not in os.environ:
                apply_terminal_config_to_env(env=None, override=False)
    finally:
        _reapply_kanban_placement()
        # Re-render cap-dependent schema text now that the bridge has run.
        # In `finally` so a partial/failed bridge still leaves the schema
        # agreeing with whatever the enforcement path will actually apply —
        # the two must never disagree, in either direction.
        _refresh_terminal_schema_limits()


def _reapply_kanban_placement() -> None:
    """Keep a dispatcher worker-host placement over config-bridged values (#1522).

    A kanban worker spilled onto a pool host gets its ``TERMINAL_*`` values in
    ``KANBAN_WORKER_PLACEMENT``. The config.yaml bridge above overrides env with
    the profile's ``terminal`` section (e.g. ``backend: local``), which would
    silently run the tools on the dispatcher host again. Re-asserting after
    every bridge keeps the placement; on a worker placed at boot a failed
    re-apply (raise OR missing variable) is a WARN + run counter (RC-9).
    """
    from hermes_cli.kanban_worker_hosts import reapply_or_record
    reapply_or_record("terminal")


def _timeout_param_description(cap: "int | None" = None) -> str:
    """Build the ``timeout`` parameter description against the CURRENT cap.

    Kept as a function so the schema can be refreshed after the config→env
    bridge runs. Quoting a stale cap here is not cosmetic: the description is
    the only thing the model reads when choosing a timeout, so a schema saying
    600 while enforcement allows 3600 silently caps the model's own behavior
    at the old value and makes a config change look inert (#577).
    """
    if cap is None:
        cap = _foreground_max_timeout()
        # Enforcement clamps to the executor deadline (_effective_foreground_max_timeout); so must the text.
        safe = _executor_safe_foreground_timeout()
        if safe is not None:
            cap = min(cap, safe)
    text = (
        f"Max seconds to wait (default: 180, foreground max: {cap}). Returns INSTANTLY when the command "
        f"finishes. A foreground timeout above {cap}s is refused in messaging-gateway sessions (Discord, "
        f"Telegram, ...) and becomes a tracked background process elsewhere: use background=true for "
        f"anything that may take longer."
    )
    # Process-static (depends only on config), so the schema stays
    # byte-stable for the life of a conversation — prompt cache safe.
    gw = _gateway_foreground_max_timeout()
    if 0 < gw < cap:
        text += f" The limit is {gw}s in messaging-gateway sessions."
    return text


def _refresh_terminal_schema_limits() -> None:
    """Re-render cap-dependent schema text after the config→env bridge.

    ``TERMINAL_SCHEMA`` is built at import, before ``_ensure_terminal_env_bridged``
    has had a chance to publish ``terminal.max_foreground_timeout`` from
    config.yaml. Mutating the dict in place is what makes the refresh visible:
    the registry holds a REFERENCE to this same object, so rebinding the name
    would leave the registered copy stale.
    """
    try:
        props = TERMINAL_SCHEMA["parameters"]["properties"]
        props["timeout"]["description"] = _timeout_param_description()
    except Exception:
        logger.debug("terminal schema limit refresh failed", exc_info=True)


def _terminal_schema_overrides() -> dict:
    """The schema with today's caps, rendered at every get_definitions(): the import-time text cannot read the
    executor deadline (import cycle), and the bridge refresh only runs at the first tool call."""
    params = TERMINAL_SCHEMA["parameters"]
    timeout = {**params["properties"]["timeout"], "description": _timeout_param_description()}
    return {"parameters": {**params, "properties": {**params["properties"], "timeout": timeout}}}


# Default cwd per backend; plugins may declare ``default_cwd``; anything else (container backends) is "/root".
_DEFAULT_CWD_BY_BACKEND = {"ssh": "~", "vercel_sandbox": _VERCEL_SANDBOX_DEFAULT_CWD}


def _backend_default_cwd(env_type: str) -> str:
    if env_type == "local":
        return _safe_getcwd()
    if env_type in _DEFAULT_CWD_BY_BACKEND:
        return _DEFAULT_CWD_BY_BACKEND[env_type]
    declared = _plugin_env_flag(env_type, "default_cwd", None)
    # "~" is each sandbox's own home, expanded inside it; otherwise only an absolute in-sandbox path
    # (a relative value would be anchored on the host).
    if isinstance(declared, str) and (declared == "~" or declared.startswith("/")):
        return declared
    return "/root"


def _resolve_config_cwd(env_type: str, mount_docker_cwd: bool) -> tuple:
    """``(cwd, host_cwd)`` from TERMINAL_CWD for *env_type*.

    Container backends are sanity-checked: with Docker cwd passthrough the host
    path is remapped to /workspace and tracked as host_cwd; otherwise host paths
    are discarded in favor of the backend default.
    """
    default_cwd = _backend_default_cwd(env_type)
    cwd = _tenv("TERMINAL_CWD", default_cwd)
    from hermes_cli.config import _is_ssh_remote_tilde_cwd
    from terminal_backends.hosted_scope import hosted_scope
    # The backend's own default is an in-sandbox path: its ``~`` is the sandbox home, not ours. So is a
    # hosted scope's ``~``: it names that agent's sandbox home, never this host's HOME.
    if cwd and cwd != default_cwd and not _is_ssh_remote_tilde_cwd(env_type, cwd) and hosted_scope() is None:
        cwd = os.path.expanduser(cwd)
    host_cwd = None
    if env_type == "docker" and mount_docker_cwd:
        candidate = os.path.abspath(os.path.expanduser(_tenv("TERMINAL_CWD") or _safe_getcwd()))
        if (
            _is_host_cwd(candidate)
            or (os.path.isabs(candidate) and os.path.isdir(candidate) and not candidate.startswith(("/workspace", "/root")))
        ):
            host_cwd = candidate
            cwd = "/workspace"
    elif env_type == "docker" and _is_windows_drive_path(cwd):
        # A Windows workspace cannot exist inside the Linux container. Bind it
        # even when docker_mount_cwd_to_workspace is off; the env retargets cwd
        # to the mount (which may not be /workspace).
        candidate = os.path.expanduser(cwd)
        if os.name == "nt":
            candidate = os.path.abspath(candidate)
        if os.path.isdir(candidate):
            host_cwd = candidate
            cwd = candidate
        else:
            logger.info("Ignoring TERMINAL_CWD=%r for %s backend "
                        "(host/relative path won't work in sandbox). Using %r instead.",
                        cwd, env_type, default_cwd)
            cwd = default_cwd
    elif _is_container_backend(env_type) and cwd and _is_unusable_container_cwd(cwd) and cwd != default_cwd:
        logger.info("Ignoring TERMINAL_CWD=%r for %s backend "
                    "(host/relative path won't work in sandbox). Using %r instead.",
                    cwd, env_type, default_cwd)
        cwd = default_cwd
    return cwd, host_cwd


def _get_env_config() -> dict[str, Any]:
    """Resolve the terminal configuration dict from TERMINAL_* env vars."""
    from hermes_cli.config_defaults import DEFAULT_SANDBOX_IMAGE as default_image
    _ensure_terminal_env_bridged()
    _reapply_kanban_placement()
    env_type = _tenv("TERMINAL_ENV", "local")
    mount_docker_cwd = _tenv_bool("TERMINAL_DOCKER_MOUNT_CWD_TO_WORKSPACE", "false")

    # Container/docker-only payloads are parsed only when such a backend is
    # selected: a stale or invalid Docker value bridged from config.yaml must
    # not make local terminal/execute_code unusable.
    if _is_container_backend(env_type):
        container_cpu = _parse_env_var("TERMINAL_CONTAINER_CPU", "1", float, "number")
        container_memory = _parse_env_var("TERMINAL_CONTAINER_MEMORY", "5120")
        container_disk = _parse_env_var("TERMINAL_CONTAINER_DISK", "51200")
    else:
        container_cpu, container_memory, container_disk = 1.0, 5120, 51200

    if env_type == "docker":
        docker_forward_env = _parse_env_var("TERMINAL_DOCKER_FORWARD_ENV", "[]", json.loads, "valid JSON")
        docker_volumes = _parse_env_var("TERMINAL_DOCKER_VOLUMES", "[]", json.loads, "valid JSON")
        docker_env = _parse_env_var("TERMINAL_DOCKER_ENV", "{}", json.loads, "valid JSON")
        docker_extra_args = _parse_env_var("TERMINAL_DOCKER_EXTRA_ARGS", "[]", json.loads, "valid JSON")
        docker_shm_size = _tenv("TERMINAL_DOCKER_SHM_SIZE", "1g")
    else:
        docker_forward_env, docker_volumes, docker_env, docker_extra_args, docker_shm_size = [], [], {}, [], "1g"

    cwd, host_cwd = _resolve_config_cwd(env_type, mount_docker_cwd)

    return {
        "env_type": env_type,
        "modal_mode": coerce_modal_mode(_tenv("TERMINAL_MODAL_MODE", "auto")),
        "docker_image": _tenv("TERMINAL_DOCKER_IMAGE", default_image),
        "docker_image_pinned": _tenv("TERMINAL_DOCKER_IMAGE_PINNED", "0") == "1",
        "docker_forward_env": docker_forward_env,
        "modal_image": _tenv("TERMINAL_MODAL_IMAGE", default_image),
        "daytona_image": _tenv("TERMINAL_DAYTONA_IMAGE", default_image),
        "vercel_runtime": _tenv("TERMINAL_VERCEL_RUNTIME", "").strip(),
        "vercel_image": _tenv("TERMINAL_VERCEL_IMAGE", "").strip(),
        "cwd": cwd,
        "host_cwd": host_cwd,
        "docker_mount_cwd_to_workspace": mount_docker_cwd,
        "timeout": _parse_env_var("TERMINAL_TIMEOUT", "180"),
        "lifetime_seconds": _parse_env_var("TERMINAL_LIFETIME_SECONDS", "300"),
        # SSH-specific config
        "ssh_host": _tenv("TERMINAL_SSH_HOST", ""),
        "ssh_user": _tenv("TERMINAL_SSH_USER", ""),
        "ssh_port": _parse_env_var("TERMINAL_SSH_PORT", "22"),
        "ssh_key": _tenv("TERMINAL_SSH_KEY", ""),
        # Internal bridge: a kanban pool placement turns ~/.hermes file sync
        # off (KWLB: one shared kanbanw login serves every profile).
        "ssh_sync_files": _tenv_bool("TERMINAL_SSH_SYNC_FILES", "true"),
        # Internal bridge (kanban placement): per-run ControlMaster socket and
        # the file ssh's own diagnostics go to (``ssh -E``).
        "ssh_control_scope": _tenv("TERMINAL_SSH_CONTROL_SCOPE", ""),
        "ssh_log_file": _tenv("TERMINAL_SSH_LOG_FILE", ""),
        "ssh_passthrough_env": _tenv_bool("TERMINAL_SSH_PASSTHROUGH_ENV", "true"),
        # Exported env carries across commands (cwd always does). SSH follows
        # terminal.persistent_shell; local has its own knob. Both default on.
        "ssh_persistent": _tenv_bool(
            "TERMINAL_SSH_PERSISTENT", _tenv("TERMINAL_PERSISTENT_SHELL", "true"),
        ),
        "local_persistent": _tenv_bool("TERMINAL_LOCAL_PERSISTENT", "true"),
        # Container resources (MB); ignored for local/ssh.
        "container_cpu": container_cpu,
        "container_memory": container_memory,
        "container_disk": container_disk,
        "container_persistent": _tenv_bool("TERMINAL_CONTAINER_PERSISTENT", "true"),
        "docker_volumes": docker_volumes,
        "docker_env": docker_env,
        "docker_run_as_host_user": _tenv_bool("TERMINAL_DOCKER_RUN_AS_HOST_USER", "false"),
        "docker_snap_compat": _tenv_bool("TERMINAL_DOCKER_SNAP_COMPAT", "false"),
        "docker_network": _tenv_bool("TERMINAL_DOCKER_NETWORK", "true"),
        "docker_extra_args": docker_extra_args,
        "docker_shm_size": docker_shm_size,
        # Cross-process reuse: attach to a labeled container at startup
        # instead of starting fresh; false = per-process isolation.
        "docker_persist_across_processes": _tenv_bool("TERMINAL_DOCKER_PERSIST_ACROSS_PROCESSES", "true"),
        "docker_shared_container_key": _tenv("TERMINAL_DOCKER_SHARED_CONTAINER_KEY", "").strip(),
        "docker_orphan_reaper": _tenv_bool("TERMINAL_DOCKER_ORPHAN_REAPER", "true"),
    }


def _cleanup_thread_worker():
    """Background thread worker that periodically cleans up inactive environments."""
    while _cleanup_running:
        with _quiet("Error in cleanup thread", level=logging.WARNING):
            _cleanup_inactive_envs(_get_env_config()["lifetime_seconds"])
        for _ in range(60):
            if not _cleanup_running:
                break
            time.sleep(1)


def _start_cleanup_thread():
    """Start the background cleanup thread if not already running."""
    global _cleanup_thread, _cleanup_running

    with _env_lock:
        if _cleanup_thread is None or not _cleanup_thread.is_alive():
            _cleanup_running = True
            _cleanup_thread = threading.Thread(target=_cleanup_thread_worker, daemon=True)
            _cleanup_thread.start()


def _stop_cleanup_thread():
    """Stop the background cleanup thread."""
    global _cleanup_running
    _cleanup_running = False
    if _cleanup_thread is not None:
        try:
            _cleanup_thread.join(timeout=5)
        except (SystemExit, KeyboardInterrupt):
            pass


def _atexit_cleanup():
    """Stop the cleanup thread and shut down all remaining sandboxes on exit."""
    _stop_cleanup_thread()
    if _active_environments:
        logger.info("Shutting down %d remaining sandbox(es)...", len(_active_environments))
        # Snapshot BEFORE cleanup_all_environments empties the dict, then
        # block briefly so docker stop/rm completes before the interpreter
        # exits — otherwise daemon cleanup threads die mid-`docker stop` and
        # Exited containers pile up on the host.
        envs_to_wait = list(_active_environments.values())
        cleanup_all_environments()
        for env in envs_to_wait:
            wait_fn = getattr(env, "wait_for_cleanup", None)
            if wait_fn is not None:
                with _quiet("wait_for_cleanup raised on exit"):  # never block shutdown on a bad backend
                    wait_fn(timeout=15.0)
    drain_teardown_workers()

atexit.register(_atexit_cleanup)


def _command_requires_pipe_stdin(command: str) -> bool:
    """True when PTY mode would break a stdin-driven command: `gh auth login
    --with-token` waits for EOF on piped stdin, and under a PTY
    `process.submit()` only sends a newline, so it hangs forever."""
    normalized = " ".join(command.lower().split())
    return normalized.startswith("gh auth login") and "--with-token" in normalized


from tools.terminal_tool_guards import (
    _docker_volume_uses_host_path, _foreground_background_guidance, _safe_command_preview, _validate_workdir,
    gateway_lifecycle_block, home_deletion_block, locked_skill_block, pkill_argorder_block, self_repo_block,
    trailing_amp_background_command,
)
from tools.terminal_tool_background import _YIELDED_NOTE, spawn_background_process, yield_to_background_handler
from tools.terminal_tool_result import _cwd_fallback_note, finalize_foreground_result


from tools.terminal_tool_poll_guard import _gateway_polling_loop_guidance, _worker_ci_wait_guidance


def _resolve_notification_flag_conflict(*, notify_on_complete: bool, watch_patterns, background: bool) -> tuple:
    """Resolve notify_on_complete + watch_patterns both set: drop watch_patterns
    (combined they produce duplicate async notifications — one per match plus
    one on exit — that can spam the user long after the process ends).
    Returns ``(watch_patterns_to_use, conflict_note)``; note is "" without conflict."""
    if background and notify_on_complete and watch_patterns:
        return None, (
            "watch_patterns ignored because notify_on_complete=True; "
            "these two flags produce duplicate notifications when combined"
        )
    return watch_patterns, ""


def _under_refused_host_cwd(path: str, env) -> bool:
    """True when *path* is, or is under, the host cwd the Docker backend declined to bind (both sides
    resolved, so a symlink alias or ``..`` into it counts and a ``..`` out of it does not)."""
    refused = getattr(env, "refused_host_cwd", None) if env is not None else None
    return isinstance(path, str) and isinstance(refused, str) and is_within_host_dir(path, refused)


def _rewrite_via_env_mount(path: str, env) -> str | None:
    """Container path for *path* when *env* bind-mounted that host directory."""
    if env is None or not path:
        return None
    host = getattr(env, "host_cwd", None)
    mount = getattr(env, "host_cwd_mount", None)
    if not isinstance(host, str) or not host or not mount:
        return None
    return translate_mounted_host_path(path, host, mount)


def _mount_envs(env):
    if env is not None:
        return [env]
    return list(_active_environments.values())


def _container_visible_cwd(path: str, env_type: str | None, env=None) -> str:
    if not path or not _is_container_backend(env_type or ""):
        return path
    for item in _mount_envs(env):
        translated = _rewrite_via_env_mount(path, item)
        if translated:
            return translated
    return path


def _container_visible_default(default_cwd: str, env_type: str | None, env=None) -> str:
    """Point a planner ``/workspace`` assumption at the mount that actually holds the host cwd."""
    if not _is_container_backend(env_type or ""):
        return default_cwd
    for item in _mount_envs(env):
        mount = getattr(item, "host_cwd_mount", None)
        host = getattr(item, "host_cwd", None)
        if not mount or not host or mount == default_cwd:
            continue
        if default_cwd == "/workspace" or _is_unusable_container_cwd(default_cwd):
            return mount
    return default_cwd


def _local_shell_home(env, *, background: bool = False) -> Optional[str]:
    """HOME of the local shell a command launches in (the guards' model of its env), for ``~`` workdirs."""
    try:
        from tools.terminal_tool_guards import _effective_local_run_env
        home = _effective_local_run_env(env, background=background).get("HOME")
    except Exception:
        home = None
    return home or os.path.expanduser("~")


def _resolve_command_cwd(
    *,
    workdir: Optional[str],
    default_cwd: str,
    session_key: Optional[str] = None,
    env_type: Optional[str] = None,
    mounted_host: Optional[str] = None,
    env=None,
    background: bool = False,
) -> str:
    """cwd for a command: explicit ``workdir`` > the session's own cwd record >
    ``default_cwd``.

    The record is written after every completed command of THIS session, so
    it is the session's ``cd`` state with no shared-env ambiguity. On
    container backends a recorded HOST path (a desktop/TUI surface registering
    its workspace) is unusable in the sandbox — ``cd <host path>`` fails with
    exit 126 — so it is discarded in favor of ``default_cwd``.

    A recorded cwd that IS the host directory mounted at ``/workspace`` is
    classified unusable before the ``/Users`` / ``/home`` / drive-letter
    heuristic (``/mnt/...``, ``/srv/...`` are absolute and miss that heuristic)
    and remapped to ``/workspace`` so the session wrapper does not ``cd`` to it.

    Same guard class as the env-creation sanitizers (#50636, #54447); this is the per-command sibling site.
    """
    if workdir:
        resolved = coerce_ssh_remote_cwd(_container_visible_cwd(workdir, env_type, env), env_type)
        # A relative workdir is joined ONCE onto this call's own cwd (record, else default) and returned
        # absolute, so the guards and the launch judge one directory: the shell otherwise ran `cd sub` from the
        # shared env.cwd while the guards joined it onto this process's cwd (t_09df9eb7). Remote backends
        # (docker/ssh/...) get a posix join onto their remote cwd (``~``-prefixed stays literal for ssh).
        local = (env_type or "local") == "local"
        if resolved and resolved.startswith("~"):
            # Never joined. On local a leading ``~``/``~/`` becomes the HOME the command's shell will have,
            # so the guards and the launch get one absolute path; ``~user`` (and every remote ``~``) stays
            # literal for the shell to expand.
            if local and (resolved == "~" or resolved.startswith("~/")):
                home = _local_shell_home(env, background=background)
                if home:
                    resolved = home + resolved[1:]
            return resolved
        if resolved and not (os.path.isabs(resolved) if local else resolved.startswith("/")):
            base = _resolve_command_cwd(
                workdir=None, default_cwd=default_cwd, session_key=session_key, env_type=env_type,
                mounted_host=mounted_host, env=env,
            )
            if base:
                # Joined, not normalised: ``..`` is left for the shell to resolve (``~/..`` must stay that on
                # ssh). Only ``.`` segments are dropped, which never changes the directory.
                join = os.path if local else posixpath
                parts = [p for p in (resolved.replace(os.sep, "/") if local else resolved).split("/") if p not in ("", ".")]
                resolved = join.join(base, *parts) if parts else base
        return resolved
    recorded = get_session_cwd(session_key)
    if env_type and _is_container_backend(env_type) and _under_refused_host_cwd(default_cwd, env):
        # A plan default at or under the unmounted host dir: use the container's own /workspace,
        # the same cwd the Docker backend starts in for it.
        default_cwd = "/workspace"
    if recorded and env_type and _is_container_backend(env_type) and _under_refused_host_cwd(recorded, env):
        # A refused host cwd can reach env.cwd only when the container itself reports that spelling.
        if recorded == getattr(env, "cwd", None):
            return recorded
        return _container_visible_default(default_cwd, env_type, env)
    if recorded and env_type and _is_container_backend(env_type) and _is_unusable_container_cwd(
        recorded, mounted_host=mounted_host
    ) and not _in_sandbox_home(recorded, env):
        visible = _container_visible_cwd(recorded, env_type, env)
        if visible != recorded:
            return visible
        if _is_mounted_host_cwd(recorded, mounted_host):
            logger.info(
                "Remapping recorded session cwd %r for %s backend "
                "(mounted host directory). Using '/workspace' instead.",
                recorded, env_type,
            )
            return "/workspace"
        logger.info(
            "Ignoring recorded session cwd %r for %s backend "
            "(host/relative path won't work in sandbox). Using %r instead.",
            recorded, env_type, default_cwd,
        )
        return _container_visible_default(default_cwd, env_type, env)
    return coerce_ssh_remote_cwd(recorded or _container_visible_default(default_cwd, env_type, env), env_type)


def _error_json(error: str, *, exit_code: int = -1, status: Optional[str] = None, **extra) -> str:
    """The terminal error envelope: ``output``/``exit_code``/``error`` (+ ``status``, extras)."""
    body: dict[str, Any] = {"output": "", "exit_code": exit_code, "error": error}
    if status is not None:
        body["status"] = status
    body.update(extra)
    return json.dumps(body, ensure_ascii=False)


def _fatal_error_json(e: BaseException) -> str:
    """Log the traceback and return the redacted error+traceback envelope (no traceback in a hosted scope).

    Exception text can embed the failing command line (and any secrets inline
    in it), so both fields are force-redacted before reaching the model.
    """
    import traceback
    from terminal_backends.hosted_scope import hosted_scope
    tb_str = traceback.format_exc()
    logger.error("terminal_tool exception:\n%s", tb_str)
    body = {
        "output": "",
        "exit_code": -1,
        "error": _redact_terminal_error_text(f"Failed to execute command: {e}"),
    }
    # A hosted agent gets no traceback: it names this host's checkout and interpreter paths.
    if hosted_scope() is None:
        body["traceback"] = _redact_terminal_error_text(tb_str)
    body["status"] = "error"
    return json.dumps(body, ensure_ascii=False)


class _Rejected(Exception):
    """Carries a finished tool-result JSON out of the planning/guard helpers, so
    each early-return site is one ``raise`` instead of an isinstance-checked
    ``str | plan`` union at the caller."""

    def __init__(self, result_json: str):
        super().__init__(result_json)
        self.result_json = result_json


@dataclass
class _ApprovalVerdict:
    """Outcome of the pre-exec guard pass.

    ``note`` is the audit note attached to the result. ``approved_run`` is True
    when a human approved it or its caller vetted it via ``force``; it drives
    the clean-interrupt-slate clear before ``env.execute`` so an approved command
    can't be SIGINT-killed by a bit that landed during the approval-wait.
    """
    note: Optional[str] = None
    approved_run: bool = False


def _run_approval_guards(command: str, env_type: str, config: dict[str, Any], *, force: bool) -> _ApprovalVerdict:
    """Run the command guards; ``force`` skips the approval layers but not the floor
    (``check_preconfirmed_command_guards``).
    Raises :class:`_Rejected` when the command may not run (denied, or pending
    gateway approval)."""
    has_host_access = _docker_has_host_access(config)
    if force:
        approval = _check_preconfirmed_guards(command, env_type, has_host_access=has_host_access)
        if approval["approved"]:
            return _ApprovalVerdict(approved_run=True)
    else:
        approval = _check_all_guards(command, env_type, has_host_access=has_host_access)
    if not approval["approved"]:
        if approval.get("status") == "pending_approval":  # gateway ask mode
            raise _Rejected(_error_json(
                "", status="pending_approval",
                approval_pending=True,
                command=approval.get("command", command),
                description=approval.get("description", "command flagged"),
                pattern_key=approval.get("pattern_key", ""),
                smart_denied=approval.get("smart_denied", False),
                allow_permanent=approval.get("allow_permanent", True),
            ))
        desc = approval.get("description", "command flagged")
        fallback_msg = (
            f"Command denied: {desc}. "
            "Use the approval prompt to allow it, or rephrase the command."
        )
        raise _Rejected(_error_json(approval.get("message", fallback_msg), status="blocked",
                                    **({"user_summary": approval["user_summary"]} if approval.get("user_summary") else {})))
    desc = approval.get("description", "flagged as dangerous")
    if approval.get("user_approved"):
        return _ApprovalVerdict(
            note=f"Command required approval ({desc}) and was approved by the user.",
            approved_run=True,
        )
    if approval.get("smart_approved"):
        return _ApprovalVerdict(note=f"Command was flagged ({desc}) and auto-approved by smart approval.")
    if approval.get("pre_approved"):
        from approval.provenance import preapproval_note
        return _ApprovalVerdict(note=preapproval_note(approval["pre_approved"]))
    return _ApprovalVerdict()


@dataclass
class _ExecPlan:
    """Per-call execution parameters resolved before any environment is touched."""
    config: dict[str, Any]
    env_type: str
    effective_task_id: str
    image: str
    cwd: str
    host_cwd: Optional[str]
    effective_timeout: int
    # Backends a cached env under ``effective_task_id`` may run on (:func:`_task_backends`).
    backends: frozenset[str]
    # Set when a foreground call asked for more than FOREGROUND_MAX_TIMEOUT and was promoted to a
    # tracked background process instead of being refused (the requested seconds, for the note).
    promoted_from_foreground_timeout: Optional[int] = None
    # Set when a foreground `cmd &` (the trailing `&` its only backgrounding) is run as
    # terminal(command="cmd", background=true) instead of being refused: the command to run.
    auto_background_command: Optional[str] = None


_PROMOTED_NOTE = (
    "Requested foreground timeout {requested}s exceeds the {cap}s cap, so this command was started as a "
    "tracked background process with notify_on_complete=true instead of being refused. Do NOT re-run it. "
    "Its completion (exit code + output tail) arrives as a notification; if you need it sooner, block on it "
    "with process_manage(action=\"wait\", session_id=..., timeout=120) instead of polling."
)


def _plan_execution(
    command: Any, *, task_id: Optional[str], timeout: Optional[int],
    background: bool, _host_local: bool,
) -> _ExecPlan:
    """Resolve backend, env-cache key, image, cwd and timeout for one call.

    Raises :class:`_Rejected` when the call is rejected up front (non-string
    command, non-positive or over-cap timeout, a foreground command that must
    run in the background).
    """
    if not isinstance(command, str):
        logger.warning("Rejected invalid terminal command value: %s", type(command).__name__)
        raise _Rejected(_error_json(
            f"Invalid command: expected string, got {type(command).__name__}", status="error",
        ))

    config = _get_env_config()
    # Per-task overrides (RL/benchmark envs, ACP workspace cwd, a device task's bound backend) win
    # over the global env-var config; ``resolve_task_overrides`` reads the raw task id first, then
    # the collapsed container id.
    overrides = resolve_task_overrides(task_id)
    env_type = "local" if _host_local else task_env_type(config, overrides)

    # Fail closed under a refusal scope: the routed profile's terminal
    # policy could not be resolved, so running with the launch process's
    # ambient policy is forbidden.
    # See #68559.
    if not _host_local:
        from terminal_backends.terminal_scope import enforce_no_refusal

        enforce_no_refusal()

    effective_task_id = _resolve_container_task_id(task_id)
    if _host_local:
        # Control-plane children run beside this interpreter, never inside
        # the configured Docker/SSH backend; keep their env cache separate.
        effective_task_id = f"host-local-{effective_task_id}"

    image = _select_image(env_type, overrides, config)

    cwd = coerce_ssh_remote_cwd(
        overrides.get("cwd") or get_session_cwd(task_id) or config["cwd"], env_type)
    host_cwd = _resolve_task_host_cwd(config, task_id)
    # config["cwd"] was sanitized for container backends in _get_env_config
    # but an override / session record is raw: a host path would reach
    # `docker run -w` and fail with exit 125. Re-apply the guard to the
    # resolved cwd; when the host path IS this session's mounted workspace,
    # remap to /workspace instead of discarding it. Mount equality is part of
    # the unusable check so /mnt and /srv are not left as the container cwd.
    if _is_container_backend(env_type) and _is_unusable_container_cwd(cwd, mounted_host=host_cwd):
        remapped = "/workspace" if host_cwd else config["cwd"]
        if cwd != remapped:
            logger.info(
                "Remapping host/relative cwd override %r for %s backend "
                "(won't exist in sandbox). Using %r instead.",
                cwd, env_type, remapped,
            )
        cwd = remapped
    # Reject non-positive timeouts before deadline math: ``timeout or
    # default`` would silently turn 0 into the default, and a negative
    # value is truthy and would fire an immediate "-Ns" timeout.
    if timeout is not None and timeout <= 0:
        raise _Rejected(tool_error(f"timeout must be a positive number of seconds (got {timeout})."))
    guidance = _worker_ci_wait_guidance(command)
    if guidance:
        raise _Rejected(_error_json(guidance, status="error"))
    promoted = None
    fg_max, gw_capped = FOREGROUND_MAX_TIMEOUT, False
    if not background:
        # An over-cap foreground timeout is a bounded job the caller wants to wait for (test suites,
        # builds). Refusing it only bought a mechanical retry: 454 refusals in one run, every one
        # re-sent lower/split/background. Promote to a tracked background process instead; the
        # caller is told in the result. The `&`/nohup/server guidance below stays a refusal: those
        # need the command itself rewritten, which the tool cannot do safely.
        # The detachment guidance applies whether or not the call is promoted: a promoted `cmd &`
        # would start a tracked shell that exits at once while its payload runs untracked.
        # Exception: a lone TRAILING `&` is unambiguous (the caller asked for exactly what
        # background=true does), so run it that way instead of spending a model turn on a resend.
        auto_bg = trailing_amp_background_command(command)
        if auto_bg is None:
            guidance = _foreground_background_guidance(command)
            # Messaging-gateway turns additionally refuse in-turn polling loops (the chat is deaf
            # while a foreground call runs); CLI/TUI/kanban behavior is unchanged.
            if not guidance and _is_messaging_gateway_turn():
                guidance = _gateway_polling_loop_guidance(command)
            if guidance:
                raise _Rejected(_error_json(guidance, status="error"))
            # The cap is re-read after the config→env bridge (never the import-time constant) and is
            # tighter inside a messaging-gateway turn (``terminal.gateway_max_foreground_timeout``).
            fg_max, gw_capped = _effective_foreground_max_timeout()
            if timeout and timeout > fg_max:
                if gw_capped or _is_messaging_gateway_turn():
                    # Fork #1012: a messaging-gateway turn keeps the REFUSAL (whichever cap binds).
                    # Promotion to a tracked background process is for CLI/TUI/kanban turns; a chat
                    # user cannot Ctrl-C and must be told to background explicitly.
                    raise _Rejected(tool_error(
                        f"Foreground timeout {timeout}s exceeds the maximum of "
                        f"{fg_max}s for messaging-gateway sessions: while a "
                        f"foreground call runs, this chat cannot answer new "
                        f"messages. Use background=true and collect the result "
                        f"with process_manage(action='wait', timeout=...), or hand work "
                        f"longer than ~10 min to a kanban card or cron job."
                    ))
                promoted = timeout
    else:
        auto_bg = None
    effective_timeout = timeout or config["timeout"]
    if not background and auto_bg is None and promoted is None:
        # A long configured default (terminal.timeout) must not smuggle an over-cap wait into a
        # messaging turn, or past the executor deadline, when the model omits timeout.
        if gw_capped and effective_timeout > fg_max:
            effective_timeout = fg_max
        safe = _executor_safe_foreground_timeout()
        if safe is not None and effective_timeout > safe:
            effective_timeout = safe

    return _ExecPlan(
        config=config, env_type=env_type, effective_task_id=effective_task_id,
        image=image, cwd=cwd, host_cwd=host_cwd, effective_timeout=effective_timeout,
        backends=frozenset({env_type}) if _host_local else _task_backends(env_type, overrides),
        promoted_from_foreground_timeout=promoted, auto_background_command=auto_bg,
    )


_PROMOTED_NOTE_WAIT_ONLY = (
    "Requested foreground timeout {requested}s exceeds the {cap}s cap, so this command was started as a "
    "tracked background process instead of being refused. Do NOT re-run it. This session cannot receive "
    "completion notifications: call process_manage(action=\"wait\", session_id=...). One wait call blocks for at most "
    "{wait_cap}s, then returns status \"timeout\" if the process is still running: call it again on the same "
    "session_id until the status is \"exited\"."
)


def _with_promoted_note(result_json: str, requested_timeout: int) -> str:
    """Attach the foreground->background promotion note to a spawn result (unchanged on error). The
    note only promises a notification when the spawn actually kept notify_on_complete (finite sessions
    such as one-shot runners cannot route one back; the spawn already said so and cleared the flag)."""
    from terminal_backends.process_registry import wait_max_timeout

    try:
        data = json.loads(result_json)
    except (TypeError, ValueError):
        return result_json
    if not isinstance(data, dict) or data.get("error"):
        return result_json
    template = _PROMOTED_NOTE if data.get("notify_on_complete") else _PROMOTED_NOTE_WAIT_ONLY
    data["promoted_from_foreground"] = template.format(
        requested=requested_timeout, cap=_effective_foreground_max_timeout()[0],
        wait_cap=wait_max_timeout())
    return json.dumps(data, ensure_ascii=False)


def _env_before_consent(plan: _ExecPlan, task_id: Optional[str]) -> Any:
    """The guards' env: local now; a live sandbox from ONE lookup (no is-live/eviction race); else None, made after consent."""
    if plan.env_type == "local":
        return _acquire_env(plan, task_id)
    with _env_lock:
        return _lookup_active_env(plan.effective_task_id, task_id, plan.backends)


_OUT_OF_ROOM_ERROR = _error_json("Terminal pre-execution safety checks ran out of memory or stack; the command was not run. "
                                 "Retry the call, or use a smaller command.", status="error")


def _bounded_pre_exec_block(
    command: str, *, env: Any, plan: _ExecPlan, workdir: Optional[str], session_key: str, cwd: str, background: bool,
) -> None:
    """:func:`_pre_exec_block` under the command's deadline (its psutil probe has wedged for an hour, #111922); no verdict
    fails CLOSED. ``env=None`` (a sandbox not started yet) is guarded through a cwd-only stand-in; /stop still reaches it."""
    env = SimpleNamespace(cwd=plan.cwd, host_cwd=plan.host_cwd) if env is None else env
    timeout = max(plan.effective_timeout, _PRE_EXEC_GUARD_MIN_TIMEOUT_S)
    token = acting_for_tid.set(threading.current_thread().ident)
    try:
        bounded = run_bounded_sync(lambda: _pre_exec_block(command, env=env, env_type=plan.env_type, cwd=cwd,
                                                           workdir=workdir, session_key=session_key,
                                                           background=background),
                                   timeout, label="terminal.pre-exec-guard")
    except (MemoryError, RecursionError):
        raise _Rejected(_OUT_OF_ROOM_ERROR) from None
    finally:
        acting_for_tid.reset(token)
    if bounded.timed_out:
        raise _Rejected(_error_json(f"Terminal pre-execution safety checks did not finish within {timeout}s; "
                                    "the command was not run. Retry the call.", status="error"))


def _acquire_env(plan: _ExecPlan, task_id: Optional[str]) -> Any:
    """Cached env for the task, else create it under the per-task creation lock.

    Concurrent calls for the same task_id wait for the first sandbox instead
    of each creating their own; the cache is re-checked under that lock.
    Raises :class:`_Rejected` with the ``"disabled"`` envelope when creation
    raises ImportError.
    """
    _start_cleanup_thread()
    env_type, eff = plan.env_type, plan.effective_task_id

    with _env_lock:
        env: Any = _lookup_active_env(eff, task_id, plan.backends)
    if env is not None:
        return env

    with _creation_locks_lock:
        task_lock = _creation_locks.setdefault(eff, threading.Lock())

    with task_lock:
        with _env_lock:
            env = _lookup_active_env(eff, task_id, plan.backends)
        if env is not None:
            return env

        logger.info("Creating new %s environment for task %s...", env_type, eff[:8])
        try:
            new_env = _create_configured_env(
                plan.config, env_type, image=plan.image, cwd=plan.cwd,
                timeout=plan.effective_timeout, task_id=eff, host_cwd=plan.host_cwd,
                overrides=resolve_task_overrides(task_id),
            )
        except ImportError as e:
            raise _Rejected(_error_json(
                _redact_terminal_error_text(f"Terminal tool disabled: environment creation failed ({e})"),
                status="disabled",
            ))

        with _env_lock:
            _active_environments[eff] = new_env
            _last_activity[eff] = time.time()
        logger.info("%s environment ready for task %s", env_type, eff[:8])
        return new_env


def _yield_kwargs(command: str, **ctx) -> dict:
    """``env.execute`` kwargs enabling yield-to-background (local backend only)."""
    handler = yield_to_background_handler(command=command, **ctx)
    return {"yield_handler": handler} if handler is not None else {}


def _run_foreground(
    command: str, env: Any, plan: _ExecPlan, *,
    task_id: Optional[str], session_id: Optional[str], session_key: str, cwd_key: str,
    workdir: Optional[str], approval_note: Optional[str], clear_interrupt: bool,
    metered: bool = True, command_cwd: Optional[str] = None,
) -> str:
    """Execute in the foreground with retry on transient errors, then finalize. ``metered``
    is False for Hermes' own control-plane commands (``_host_local``)."""
    from hermes_cli.observability.shared_metrics_harness import record_terminal_outcome
    max_retries = 3
    env_type, eff, effective_timeout = plan.env_type, plan.effective_task_id, plan.effective_timeout

    # Clean interrupt slate for an approved command, ONCE before the retry
    # loop: drop a stale bit that landed during the approval-wait so it
    # can't SIGINT the just-approved run. Do NOT re-clear inside the loop —
    # a genuine interrupt during the backoff sleep must survive and abort
    # the next attempt (rc 130).
    if clear_interrupt:
        from tools.context import clear_current_thread_interrupt
        clear_current_thread_interrupt()

    for retry_count in range(max_retries + 1):
        try:
            command_cwd = command_cwd or _resolve_command_cwd(
                workdir=workdir, default_cwd=plan.cwd, session_key=cwd_key, env_type=env_type,
                mounted_host=getattr(env, "host_cwd", None) or plan.host_cwd,
                env=env,
            )
            # bounded_capture: model-facing output keeps a head/tail window
            # while streaming so a verbose command can't OOM the gateway;
            # internal env.execute() consumers stay unbounded.
            # Only the session's inherited cwd may fall back (the result tells the model); a
            # ``workdir`` the model named is refused, or a typo would run ``rm -f ./*`` a level up.
            result = env.execute(
                command, timeout=effective_timeout, cwd=command_cwd, bounded_capture=True,
                allow_cwd_fallback=not workdir,
                **_yield_kwargs(command, env_type=env_type, cwd=command_cwd, effective_task_id=eff,
                                task_id=task_id, session_key=session_key),
            )
            break
        except Exception as e:
            if isinstance(e, MemoryError) and not isinstance(e, WorkerNotStarted):
                logger.error("Out of memory while running a command; not retried - Command: %s - Task: %s, Backend: %s",
                             _safe_command_preview(command), eff, env_type)
                return _error_json("Out of memory while the command ran, and its result is lost. The command may have run, and "
                                   "may still be running: check what it did before running it again.", status="error")
            # A backend exception (e.g. an SSH connect timeout) never reached an exit status, so it
            # is not a terminal outcome; Hermes' own deadline arrives as ``hermes_timed_out``.
            if "timeout" in str(e).lower():
                return _error_json(f"Command timed out after {effective_timeout} seconds", exit_code=124)
            # Retry on transient errors
            if retry_count < max_retries:
                wait_time = 2 ** (retry_count + 1)
                logger.warning("Execution error, retrying in %ds (attempt %d/%d) - Command: %s - Error: %s: %s - Task: %s, Backend: %s",
                               wait_time, retry_count + 1, max_retries, _safe_command_preview(command), type(e).__name__, e, eff, env_type)
                time.sleep(wait_time)
                continue
            logger.error("Execution failed after %d retries - Command: %s - Error: %s: %s - Task: %s, Backend: %s",
                         max_retries, _safe_command_preview(command), type(e).__name__, e, eff, env_type)
            return _error_json(_redact_terminal_error_text(f"Command execution failed: {type(e).__name__}: {e}"))

    if result.get("yielded_session_id"):  # handed to the background: no exit status yet
        # The command keeps running in the shell with no report yet: its GIT_* state is UNKNOWN until a
        # later command reports (Prism 867a5a0fdd64).
        record_session_git_env(env_git_id(env), None, unknown=True)
        return json.dumps({
            "output": result.get("output", ""), "exit_code": None, "error": None,
            "status": "yielded_to_background", "session_id": result["yielded_session_id"],
            "pid": result.get("pid"), "notify_on_complete": True, "note": _YIELDED_NOTE,
            **({"cwd_fallback": note} if (note := _cwd_fallback_note(result.get("cwd_fallback"))) else {}),
        }, ensure_ascii=False)
    if metered:
        record_terminal_outcome(command, env_type, result)
    return finalize_foreground_result(
        command=command, result=result, env=env, env_type=env_type, effective_task_id=eff,
        task_id=task_id, session_id=session_id, session_key=cwd_key, workdir=workdir,
        command_cwd=command_cwd, approval_note=approval_note,
    )


# Floor for the pre-exec guard's share of the command deadline: a short command timeout
# (1s in tests, a few seconds in practice) must not turn the guard's own cold-start cost
# (module imports, git probes under load) into a refusal; the wedge it bounds lasted an hour.
_PRE_EXEC_GUARD_MIN_TIMEOUT_S = 30


def _refuse_missing_local_workdir(workdir: str, resolved: str) -> None:
    """An explicit ``workdir`` the model named is never swapped for a parent: a typo would run
    ``rm -f ./*`` one level up. Only a cwd the session inherited falls back (``_usable_cwd``);
    sandbox wrappers refuse it themselves (``execute(allow_cwd_fallback=False)``). *resolved* is the
    call's cwd (``_resolve_command_cwd``), judged as given: the only ``~`` left in it on local is
    ``~user``, which no launch can enter (Prism ba07ec90da32)."""
    from terminal_backends.local import _cwd_usable, _msys_to_windows_path
    if not _cwd_usable(_msys_to_windows_path(resolved)):
        raise _Rejected(_error_json(
            f"workdir {workdir} does not exist or is not accessible (not an existing directory this "
            "process can enter); the command did not run. "
            "Create it first or pass an existing directory.",
            # ``executed: False`` is the structured "refused before execution" marker the
            # compaction stub keys on; exit 126 alone reads as a command that ran and failed.
            exit_code=126, status="error", executed=False,
        ))


def _pre_exec_block(
    command: str, *, env: Any, env_type: str, cwd: str,
    workdir: Optional[str], session_key: str, background: bool = False,
) -> None:
    """Raise :class:`_Rejected` with the blocked-result JSON when the command must not run.

    Order matters: gateway lifecycle first (protects the running gateway),
    then the dangerous-workdir check, then the protected-home delete guard, the
    pkill/pgrep argument-order guard (any backend), and the self-repo guard (local only).
    The missing-workdir refusal runs before all of them, here inside the caller's deadline: its
    stat/access on a dark network mount must end in the bounded fail-closed error, not hang the call.
    """
    if workdir and env_type == "local":
        _refuse_missing_local_workdir(workdir, cwd)
    blocked = gateway_lifecycle_block(
        command=command, env=env, env_type=env_type, cwd=cwd, workdir=workdir, session_key=session_key,
    )
    if blocked:
        raise _Rejected(blocked)
    if workdir:
        workdir_error = _validate_workdir(workdir)
        if workdir_error:
            logger.warning("Blocked dangerous workdir: %s (command: %s)",
                           workdir[:200], _safe_command_preview(command))
            raise _Rejected(_error_json(workdir_error, status="blocked"))
    blocked = home_deletion_block(
        command=command, env=env, env_type=env_type, cwd=cwd, workdir=workdir, session_key=session_key,
        background=background,
    )
    if blocked:
        raise _Rejected(blocked)
    blocked = pkill_argorder_block(command=command)
    if blocked:
        raise _Rejected(blocked)
    if env_type == "local":
        blocked = (self_repo_block(command=command, cwd=cwd, workdir=workdir, session_key=session_key)
                   or locked_skill_block(command=command, cwd=cwd, workdir=workdir, session_key=session_key))
        if blocked:
            raise _Rejected(blocked)


_PTY_DISABLED_REASON = (
    "PTY disabled for this command because it expects piped stdin/EOF "
    "(for example gh auth login --with-token). For local background "
    "processes, call process_manage(action='close') after writing so it receives "
    "EOF."
)


def _degraded_result(e: EnvironmentConnectionError, task_id: Optional[str]) -> str:
    """Infrastructure failure (SSH host down, Docker daemon unreachable), distinct
    from a nonzero exit. ``terminal.degraded_mode``: warn (default) returns a
    structured degraded result with a retry hint; fail preserves the historical
    error+traceback result."""
    if _tenv("TERMINAL_DEGRADED_MODE", "warn").strip().lower() == "fail":
        return _fatal_error_json(e)
    logger.warning("terminal backend degraded: %s", e.reason)
    # Evict the possibly-broken backend so the next call re-creates it.
    with _quiet("degraded-env eviction failed"):
        _evict_environment_for_task(task_id)
    return json.dumps({
        "output": "",
        "exit_code": -1,
        "status": "degraded",
        "reason": e.reason,
        "retry_hint": e.retry_hint,
        "error": f"Terminal backend degraded: {e.reason}",
    }, ensure_ascii=False)


@one_terminal_call()  # the guards and the approval checks share one CPU limit
def terminal_tool(
    command: str,
    background: bool = False,
    timeout: Optional[int] = None,
    task_id: Optional[str] = None,
    session_id: Optional[str] = None,
    force: bool = False,
    workdir: Optional[str] = None,
    pty: bool = False,
    notify_on_complete: bool = False,
    watch_patterns: Optional[list[str]] = None,
    _host_local: bool = False,
    _completion_output_chars: int = 0,
    heartbeat: int = 0,
    persist_on_release: bool = False,
    _completion_required: bool = False,
) -> str:
    """Execute *command* in the configured terminal environment; returns a JSON string.

    ``force`` (internal, not in the model schema) marks a command its caller already
    vetted: it skips the approval layers, never the floor.
    ``workdir`` is per-command and never
    recorded as the session cwd. ``pty`` applies to the local backend only.
    ``notify_on_complete`` and ``watch_patterns`` are mutually exclusive
    background-only flags: on conflict watch_patterns is dropped. watch_patterns
    is hard rate-limited (1 notification / 15s / process) and auto-disabled
    after repeated strikes or a lifetime cap, promoting to notify_on_complete —
    use it only for rare one-shot signals on long-lived processes. ``heartbeat`` (seconds,
    background-only, implies notify_on_complete) emits a "still running + output since last
    time" event every N seconds so the agent stays current on a long job without polling.
    ``persist_on_release`` (background-only) keeps the process alive across agent-lifecycle
    cleanup — session end, context compression, error recovery, max-iteration stop — all of
    which kill the task's background processes; the owning conversation can still stop it via
    process_manage kill, and the user from the process UI (#41225).
    ``_completion_output_chars`` (internal) sizes the completion notification's output for a
    spawner whose output is the payload (a bot DM's reply); 0 keeps the usual tail.
    ``_host_local`` forces the local backend for Hermes-owned control-plane
    children (kept in a separate env cache from the configured backend).
    """
    from hermes_cli.observability.shared_metrics_loop import record_terminal_backend as _metered
    entered = time.monotonic()
    human_wait_baseline = _human_wait_seconds()
    plan = None
    try:
        plan = _plan_execution(
            command, task_id=task_id, timeout=timeout, background=background, _host_local=_host_local,
        )
        auto_bg = getattr(plan, "auto_background_command", None)
        if auto_bg is not None:
            # From here on this IS a background=true call for the stripped command: every guard
            # below (lifecycle, workdir, self-repo, dangerous-command approval) sees what runs.
            command, background = auto_bg, True
        env = _env_before_consent(plan, task_id)
        # _lookup_active_env stamps whichever of the two keys holds the env.
        from terminal_backends.environment import shell_state_scope
        with _call_in_flight(plan.effective_task_id, task_id), shell_state_scope(_shell_state_chain(task_id)):
            env_type, cwd, effective_task_id = plan.env_type, plan.cwd, plan.effective_task_id

            # The turn's session key (approvals, process ownership), else the raw task_id where
            # no session is bound.
            session_key = get_current_session_key(default="") or (task_id or "")
            cwd_key = session_cwd_key(task_id)
            # The launch path the guard must model: an explicit background call OR a foreground call the
            # timeout cap promotes (decided in the plan, above).
            launch_background = bool(background) or plan.promoted_from_foreground_timeout is not None

            def _call_cwd(on: Any) -> str:
                """The cwd of THIS call, resolved once in the shell it runs in: the guards judge the directory
                the launch uses, foreground or background (t_09df9eb7)."""
                return _resolve_command_cwd(
                    workdir=workdir, default_cwd=cwd, session_key=cwd_key, env_type=env_type,
                    mounted_host=getattr(on, "host_cwd", None) or getattr(plan, "host_cwd", None), env=on, background=launch_background)

            command_cwd = _call_cwd(env)
            _bounded_pre_exec_block(command, env=env, plan=plan, workdir=workdir, session_key=cwd_key,
                                    cwd=command_cwd, background=launch_background)
            # Pre-exec security checks (floors + dangerous command detection);
            # force: the caller already vetted the command; the floor still runs.
            verdict = _run_approval_guards(command, env_type, plan.config, force=force)
            if env is None:  # the stand-in had no backend to read a script the command names from; read it now
                env = _acquire_env(plan, task_id)
                command_cwd = _call_cwd(env)
                _bounded_pre_exec_block(command, env=env, plan=plan, workdir=workdir, session_key=cwd_key,
                                        cwd=command_cwd, background=launch_background)

            pty_disabled = pty and _command_requires_pipe_stdin(command)
            if plan.promoted_from_foreground_timeout is not None:
                # Promotion implies notify_on_complete; watch_patterns is a background-only flag the
                # caller could not have meant for a foreground call, and the two are exclusive anyway.
                background, notify_on_complete, watch_patterns = True, True, None
            if background:
                result = spawn_background_process(
                    command=command, env=env, env_type=env_type, effective_task_id=effective_task_id,
                    task_id=task_id, session_key=session_key, cwd_key=cwd_key, workdir=workdir, cwd=cwd,
                    resolved_cwd=command_cwd,  # the call's cwd, used as given: never resolved twice (t_09df9eb7)
                    mounted_host=getattr(env, "host_cwd", None) or plan.host_cwd,
                    effective_pty=pty and not pty_disabled, notify_on_complete=notify_on_complete,
                    watch_patterns=watch_patterns, approval_note=verdict.note,
                    pty_disabled_reason=_PTY_DISABLED_REASON if pty_disabled else None,
                    completion_output_chars=_completion_output_chars,
                    heartbeat_seconds=heartbeat,
                    persist_on_release=persist_on_release,
                    auto_backgrounded=auto_bg is not None and plan.promoted_from_foreground_timeout is None,
                    # Internal (code-level) spawners whose flow depends on the completion turn, e.g.
                    # bot DM delivery (#1533). Not model-settable; forwarded only when set so the
                    # sibling's signature is touched only by the callers that need it.
                    **({"completion_required": True} if _completion_required else {}),
                )
                if plan.promoted_from_foreground_timeout is not None:
                    result = _with_promoted_note(result, plan.promoted_from_foreground_timeout)
                return _metered(None if _host_local else plan, result)
            safe = _executor_safe_foreground_timeout()
            if safe is not None:
                # The executor's clock started before env setup and the guards above; wait only for
                # what is left of it, so the command's own timeout fires first (Prism bea8fe830239). The
                # human approval wait is not spent budget: the executor excludes the same counter's delta
                # (authorization_gate.excluded_seconds); automated checks stay charged (Prism 04b20f17df3b).
                human_wait = max(0.0, _human_wait_seconds() - human_wait_baseline)
                left = max(1, int(safe - (time.monotonic() - entered - human_wait)))
                if plan.effective_timeout > left:
                    plan = replace(plan, effective_timeout=left)
            return _metered(None if _host_local else plan, _run_foreground(
                command, env, plan,
                task_id=task_id, session_id=session_id, session_key=session_key, cwd_key=cwd_key,
                workdir=workdir, approval_note=verdict.note, clear_interrupt=verdict.approved_run,
                metered=not _host_local, command_cwd=command_cwd,
            ))
    except _Rejected as r:
        return r.result_json
    except EnvironmentConnectionError as e:
        return _metered(None if _host_local else plan, _degraded_result(e, task_id), error_class="tool_error")
    except Exception as e:
        return _metered(None if _host_local else plan, _fatal_error_json(e), error_class="exception")


def check_terminal_requirements() -> bool:
    """Check if all requirements for the terminal tool are met. The reason for a failure is kept for
    :func:`terminal_backend_unavailable_reason` (CLI startup notice / doctor)."""
    try:
        config = _get_env_config()
        checker = _REQUIREMENT_CHECKERS.get(config["env_type"], _check_plugin_requirements)
        return checker(config)
    except Exception as e:
        logger.error("Terminal requirements check failed: %s", e, exc_info=True)
        _record_unavailable_reason(f"the requirements check failed: {e}")
        return False


from tools.registry import registry

TERMINAL_SCHEMA = {
    "name": "terminal",
    "description": TERMINAL_TOOL_DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "command": {"type": "string"},
            "background": {
                "type": "boolean",
                "description": "Run in the background, returning a session_id. Collect a bounded job (tests, builds, deploys) with process_manage(action=wait, timeout=...) or process_manage(action=log).",
                "default": False
            },
            "timeout": {
                "type": "integer",
                "description": _timeout_param_description(FOREGROUND_MAX_TIMEOUT),
                "minimum": 1
            },
            "workdir": {
                "type": "string",
                "description": "Absolute working directory for this command only."
            },
            "pty": {
                "type": "boolean",
                "description": "With background=true: run in a pseudo-terminal for interactive CLIs (agent CLIs, REPLs), driven with process_manage(action=write/submit). Local backend only.",
                "default": False
            },
            "notify": {
                "description": "With background=true: notify=['pattern', ...] notifies when a line matches, for a readiness line on a process that never exits (e.g. ['Application startup complete']); rate-limited. Do NOT use notify=true for bounded jobs (builds, tests, deploys): use process_manage(action=wait, timeout=...); an exit notification comes back as a turn that invites a duplicate reply.",
                "anyOf": [
                    {"type": "boolean"},
                    {"type": "array", "items": {"type": "string"}}
                ]
            },
            "heartbeat": {
                "type": "integer",
                "minimum": 0,
                "default": 0,
                "description": "With background=true: notify every N seconds (min 60) with the new output; 0 disables. Only for a bounded job you must react to mid-run (merge trains, deploys); implies notify=true."
            },
            "persist_on_release": {
                "type": "boolean",
                "default": False,
                "description": "With background=true: keep the process alive after this session ends (/new, compression, error recovery, max iterations). ONLY for long jobs the user explicitly wants to outlive the conversation."
            }
            # Legacy aliases (unadvertised, still accepted): notify_on_complete
            # (bool) and watch_patterns (list). notify=true|[...] maps onto
            # them in the dispatch wrapper; explicit notify wins on conflict.
        },
        "required": ["command"]
    }
}


def _handle_terminal(args, **kw):
    from agent.terminal_approval_batch import validate_prepared_terminal
    validate_prepared_terminal(args)
    # Models sometimes send execute_code's ``code`` here; name the stray
    # argument and the right tool instead of failing on command=None.
    if "command" not in args and "code" in args:
        return tool_error(
            "terminal received a 'code' parameter, but it requires a shell "
            "command in 'command'. Use execute_code(code=...) for Python; "
            "for shell, retry as terminal(command=...)."
        )
    # `notify` is the advertised interface (true → notify_on_complete,
    # [...] → watch_patterns); the legacy args stay accepted, explicit
    # `notify` wins. Notification INTENT on a foreground call is refused with
    # the corrected call. A foreground `heartbeat` carries no intent: it has
    # no execution meaning without a tracked process, and providers that
    # materialize every schema property (or models copying a background call
    # shape) send `heartbeat=60` on ordinary commands — refusing it produced
    # identical-call retry loops (46 subagent sessions, 4 refusals each, 38 of
    # which never ran a single command), so it is normalized away instead.
    notify = args.get("notify")
    notify_on_complete = args.get("notify_on_complete", False)
    watch_patterns = args.get("watch_patterns")
    heartbeat = args.get("heartbeat") or 0
    persist_on_release = bool(args.get("persist_on_release", False))
    if not isinstance(heartbeat, int) or isinstance(heartbeat, bool) or heartbeat < 0:
        return tool_error("heartbeat must be a whole number of seconds (0 disables; positive values are clamped to min 60).")
    if not args.get("background", False):
        if notify or watch_patterns or notify_on_complete:
            return tool_error(
                "notify only applies to background commands (foreground "
                "results return directly). Either drop it, or run as "
                "terminal(command=..., background=true, notify=...)."
            )
        heartbeat = 0
        if args.get("pty", False):
            return tool_error(
                "pty requires background=true (a PTY session is interacted "
                "with via process_manage(action='write'/'submit'), which needs a "
                "tracked background process). Retry as terminal(command=..., "
                "background=true, pty=true)."
            )
        if persist_on_release:
            return tool_error(
                "persist_on_release only applies to background commands (a foreground "
                "process is awaited inline and has nothing to persist). Retry as "
                "terminal(command=..., background=true, persist_on_release=true)."
            )
    if notify is not None:
        if isinstance(notify, bool):
            notify_on_complete = notify
            watch_patterns = None
        elif isinstance(notify, list):
            watch_patterns = notify
            notify_on_complete = False
        else:
            return tool_error(
                "notify must be true/false (notify on exit) or a list of "
                "strings (notify on output pattern match)."
            )
    if heartbeat:
        notify_on_complete = True  # the heartbeat rides the completion delivery path
    return terminal_tool(
        command=args.get("command"),
        background=args.get("background", False),
        timeout=args.get("timeout"),
        task_id=kw.get("task_id"),
        session_id=kw.get("session_id"),
        workdir=args.get("workdir"),
        pty=args.get("pty", False),
        notify_on_complete=notify_on_complete,
        watch_patterns=watch_patterns,
        heartbeat=heartbeat,
        persist_on_release=persist_on_release,
    )


def _terminal_deadline_floor(args: dict) -> float | None:
    """How long this call actually blocks the tool worker, so the executor's generic
    deadline can be raised to clear it (see ToolEntry.deadline_floor).

    A background spawn and an over-cap foreground timeout (promoted to background by
    ``_build_exec_plan``) both return at once, so neither declares a floor. A foreground
    call blocks for ``timeout or TERMINAL_TIMEOUT`` — which the schema tells the model to
    set high, promising "Returns INSTANTLY when command finishes" — but never past the cap this
    session's calls are held to (``_effective_foreground_max_timeout``).
    """
    if args.get("background"):
        return None
    requested = args.get("timeout")
    try:
        requested = int(requested) if requested else 0
    except (TypeError, ValueError):
        requested = 0
    cap = _effective_foreground_max_timeout()[0]
    if requested > cap:
        return None
    if requested > 0:
        return float(requested)
    try:
        return min(float(_parse_env_var("TERMINAL_TIMEOUT", "180")), float(cap))
    except ValueError:
        return None


registry.register(
    name="terminal",
    toolset="terminal",
    schema=TERMINAL_SCHEMA,
    handler=_handle_terminal,
    check_fn=check_terminal_requirements,
    emoji="💻",
    max_result_size_chars=100_000,
    # ``code`` is the wrong-tool guard (points at execute_code); the other two are the legacy notify interface.
    compat_args=("code", "notify_on_complete", "watch_patterns"),
    deadline_floor=_terminal_deadline_floor,
    dynamic_schema_overrides=_terminal_schema_overrides,
)
