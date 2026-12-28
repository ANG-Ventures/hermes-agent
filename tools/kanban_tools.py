"""Kanban tools — structured tool-call surface for worker + orchestrator agents.

Registered only under the dispatcher (``HERMES_KANBAN_TASK`` set) or when the profile
enables the ``kanban`` toolset. Tools rather than ``hermes kanban`` shell-outs: they run
in the agent's process (reach ``kanban.db`` from a container/SSH terminal backend, no
shlex quoting of JSON metadata, structured-JSON failures). Humans use CLI/dashboard.
"""
from __future__ import annotations

import functools
import re
import json
import logging
import os
import contextlib
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from agent.delegation_context import owned_kanban_task
from agent.redact import redact_sensitive_text
from hermes_cli.goals import judge_goal
from hermes_cli.kanban_identity import safe_comment_provenance
from tools.registry import no_cache_check_fn, registry, tool_error
from hermes_cli.config import cfg_get, load_config
from hermes_cli.kanban_create_warnings import brief_warnings
from hermes_cli.kanban_db_project_link import same_dir_workspace
from hermes_cli.kanban_lazy import Module
from tools.kanban_tools_schemas import (
    KANBAN_ATTACH_SCHEMA,
    KANBAN_ATTACH_URL_SCHEMA, KANBAN_ATTACHMENT_READ_SCHEMA, KANBAN_ATTACHMENTS_SCHEMA, KANBAN_BLOCK_SCHEMA, KANBAN_COMMENT_SCHEMA,
    KANBAN_COMPLETE_SCHEMA, KANBAN_CREATE_SCHEMA, KANBAN_HEARTBEAT_SCHEMA, KANBAN_LINK_SCHEMA,
    KANBAN_LIST_DEFAULT_LIMIT, KANBAN_LIST_MAX_LIMIT, KANBAN_LIST_SCHEMA, KANBAN_REQUEST_CHANGES_SCHEMA,
    KANBAN_REQUEST_REVIEW_SCHEMA, KANBAN_SCHEDULE_SCHEMA, KANBAN_SHOW_SCHEMA, KANBAN_UNBLOCK_SCHEMA)

logger = logging.getLogger(__name__)
klh = Module("hermes_cli.kanban_linear_holds")


def _current_session_id() -> Optional[str]:
    """Resolve the active session id — see
    ``gateway.session_context.resolve_current_session_id`` for the rules.

    Thin alias so this module's call sites (and their tests) share ONE
    resolution with the ``execute_code`` child-env bridge: a sandbox script
    that writes a comment cannot be attributed differently from an in-process
    tool call in the same turn.
    """
    try:
        from gateway.session_context import resolve_current_session_id

        return resolve_current_session_id()
    except Exception:
        return os.environ.get("HERMES_SESSION_ID") or None


# --- Gating ---

def _profile_has_kanban_toolset() -> bool:
    from tools.kanban_toolset_context import kanban_toolset_requested

    requested = kanban_toolset_requested()
    if requested:
        return True
    try:
        config = load_config()
        # Preserve the legacy profile-wide opt-in for callers using bundles.
        if "kanban" in (config.get("toolsets") or []):
            return True
        if requested is not None:
            # Never borrow another platform's opt-in during schema assembly.
            return False
        # Offer-time skill discovery has no platform selection. A saved opt-in
        # makes the playbook relevant; actual schemas still use the scope above.
        from tools.toolsets import _get_platform_tools

        platforms = config.get("platform_toolsets") or {}
        return any(
            "kanban" in _get_platform_tools(config, platform, include_default_mcp_servers=False)
            for platform, names in platforms.items() if isinstance(names, list)
        )
    except Exception:
        return False


def _delegation_ctx(predicate: str, default: bool) -> bool:
    """``agent.delegation_context.<predicate>()``; ``default`` when it cannot be evaluated."""
    try:
        from agent import delegation_context
        return getattr(delegation_context, predicate)()
    except Exception:
        return default


def _is_delegated_child_context() -> bool:
    return _delegation_ctx("is_delegated_child_context", False)


def _is_dispatcher_owned_worker() -> bool:
    """False for delegate_task children AND for cron jobs fired in-process from
    a worker — i.e. whenever HERMES_KANBAN_* is present but not ours."""
    return _delegation_ctx("is_dispatcher_owned_worker_context", True)


def _owned_worker_task_id() -> Optional[str]:
    """``HERMES_KANBAN_TASK`` only when this process actually owns it.

    Every trust decision keyed on the dispatcher's task id must read it through
    here. ``HERMES_KANBAN_*`` is ordinary process env, so a nested ``hermes``
    subprocess inherits it verbatim; reading ``os.environ`` directly treats that
    inheritance as proof of ownership, which is how a nested default-profile
    agent completed its parent's card while the owning worker was still running
    (2026-08-12, card ``t_09b90233``). The authority anchor itself is
    ``agent.delegation_context``'s ``HERMES_KANBAN_OWNER_PID``.
    """
    if not _is_dispatcher_owned_worker():
        return None
    return os.environ.get("HERMES_KANBAN_TASK") or None


def _visible(*, to_env_worker: bool) -> bool:
    """check_fn core: never for delegate children; dispatcher-spawned env workers
    (HERMES_KANBAN_TASK) per flag; else the profile toolset decides."""
    if _is_delegated_child_context():
        return False
    if os.environ.get("HERMES_KANBAN_TASK") and _is_dispatcher_owned_worker():
        return to_env_worker
    return _profile_has_kanban_toolset()


@no_cache_check_fn
def _check_kanban_mode() -> bool:
    """Lifecycle tools: dispatcher workers + profiles with the ``kanban`` toolset."""
    return _visible(to_env_worker=True)


@no_cache_check_fn
def _check_kanban_orchestrator_mode() -> bool:
    """Board-routing tools (kanban_list, kanban_unblock): hidden from task workers."""
    return _visible(to_env_worker=False)


# --- Shared helpers: validation failures raise _Reject; _kanban_handler renders it ---

# Worker tools that terminate or transition a run's ownership. An unbound worker
# (HERMES_KANBAN_RUN_ID unresolvable) must not run these: expected_run_id=None
# would silently skip the run-ownership CAS in kanban_db. Non-lifecycle tools
# (heartbeat / attach / attach_url) do not terminate a run and are not gated.
_RUN_LIFECYCLE_TOOLS = frozenset({
    "kanban_complete", "kanban_block", "kanban_schedule",
    "kanban_request_review", "kanban_request_changes",
})

class _Reject(Exception):
    """Carries a finished ``tool_error`` payload out of a validation helper."""

    def __init__(self, message: str):
        super().__init__(tool_error(message))


def _check(cond: Any, message: str) -> None:
    """Reject (as a tool error) unless ``cond`` is truthy."""
    if not cond:
        raise _Reject(message)


# Keys a handler reads that its LLM-facing schema deliberately does not declare:
# ``session_id`` is provenance stamped by internal callers (31fe2290393), ``project_id``
# the pre-``project`` alias still honoured by ``_handle_create`` (e7811345c17).
# The fork's parameters (survivor claims, superseded/draft closes, home-session
# ``foreign_ok``, link kinds, per-task reasoning effort, byte-exact attach) are
# listed here as well so the handlers accept them even if the extracted schema
# module (``tools/kanban_tools_schemas.py``) lags behind this file.
_FORK_MUTATION_ARGS = frozenset({"foreign_ok"})
_UNDECLARED_ARGS: dict[str, frozenset[str]] = {
    "kanban_create": frozenset({
        "session_id", "project_id", "parents_kind", "force_reason", "wake",
        "model_override", "reasoning_effort", "force_model"}),
    # ``title`` is the pre-schema alias of ``filename`` that ``_handle_attach_url`` still honours.
    "kanban_attach_url": frozenset({"title"}),
    "kanban_list": frozenset({"all"}),
    "kanban_complete": _FORK_MUTATION_ARGS | frozenset({
        "superseded_by", "draft_ok", "draft_kind", "survivor_pr", "survivor_ref"}),
    "kanban_block": _FORK_MUTATION_ARGS,
    "kanban_schedule": _FORK_MUTATION_ARGS,
    "kanban_unblock": _FORK_MUTATION_ARGS,
    "kanban_request_review": _FORK_MUTATION_ARGS,
    "kanban_request_changes": _FORK_MUTATION_ARGS | frozenset({"coverage", "merge_main", "answer_ok"}),
    "kanban_link": _FORK_MUTATION_ARGS | frozenset({"kind"}),
    "kanban_attach": frozenset({"path", "expected_sha256"}),
}


def _persisted_identity() -> str:
    """Profile name persisted into board records (comment author, task creator).

    ``hermes_cli.profiles.current_profile_name`` resolves the profile this call runs FOR — the bound
    home override under a multiplexed tick or turn, else the dispatcher's ``HERMES_PROFILE`` pin,
    else the process home; the generic ``"worker"`` only when nothing names a profile. Never taken
    from tool args: board records are injected into future workers' prompts, so a caller-supplied
    identity could forge an authoritative-looking author (see #19713).
    """
    from hermes_cli.kanban_identity import verified_profile_author
    from hermes_cli.profiles import current_profile_name

    return verified_profile_author(current_profile_name("worker") or "worker")


def _kanban_handler(tool_name: str) -> Callable:
    """Wrap a handler so every failure is a structured tool error. ``ValueError``
    (invalid board slug, DB validation such as cycle/self-link, ``AttachmentTooLarge``)
    is reported without a traceback; anything else is logged with ``logger.exception``."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(args: dict, **kw) -> str:
            try:
                # Reject typos before a handoff can succeed without its artifacts.
                schema = registry.get_schema(tool_name)
                properties = schema["parameters"]["properties"] if schema is not None else {}
                allowed = set(properties) | _UNDECLARED_ARGS.get(tool_name, frozenset())
                unknown = sorted(set(args) - allowed)
                _check(not unknown,
                       f"{tool_name}: unknown parameter(s): {', '.join(unknown)}. "
                       f"Valid parameters: {', '.join(sorted(properties))}. Nothing changed.")
                return fn(args, **kw)
            except _Reject as e:
                return _loud_refusal(tool_name, args, e.args[0])
            except Exception as e:
                if not isinstance(e, ValueError):
                    logger.exception(f"{tool_name} failed")
                return _loud_refusal(tool_name, args, tool_error(f"{tool_name}: {e}"))
        return wrapper
    return deco


# Refusals of these tools are written to the card thread as well as returned to
# the caller: a refused block otherwise leaves the card ``running`` with an idle
# worker and nothing on the board saying why (t_0809e21a, t_791348ae run 4).
_LOUD_REFUSAL_TOOLS = frozenset({"kanban_block"})


def _loud_refusal(tool_name: str, args: dict, error: str) -> str:
    """Return *error* unchanged; for :data:`_LOUD_REFUSAL_TOOLS` also comment it on the card."""
    if tool_name not in _LOUD_REFUSAL_TOOLS:
        return error
    tid = args.get("task_id") if isinstance(args.get("task_id"), str) else None
    tid = tid or os.environ.get("HERMES_KANBAN_TASK")
    if not tid or (os.environ.get("HERMES_KANBAN_TASK") and not owned_kanban_task()):
        return error  # a run that only inherited the worker's environment writes nothing to a card, not even this
    try:
        message = json.loads(error).get("error", error)
    except (ValueError, AttributeError):
        message = error
    body = (f"{tool_name} REFUSED, the block did not land and the card status is unchanged: "
            f"{_redact(message)}")
    try:
        run_id, session_ref = safe_comment_provenance(str(tid))
        with _board(args.get("board") if isinstance(args.get("board"), str) else None,
                    verb=tool_name.removeprefix("kanban_"), card_ids=(tid,)) as (kb, conn):
            store = kb.SqliteRecordStore(conn)
            store.add_comment(str(tid), author=_persisted_identity(), body=body,
                              run_id=run_id, session_ref=session_ref)
    except Exception:
        logger.warning("%s refusal could not be recorded on %s", tool_name, tid, exc_info=True)
    return error


def _reject_delegated_child_mutation(tool_name: str) -> None:
    """A delegate_task child shares the parent's process, so inherited HERMES_KANBAN_*
    env is not proof of ownership: it may report findings but must not mutate."""
    if _delegation_ctx("is_delegated_child_process_context", False):
        raise _Reject(
            f"{tool_name} refused: delegate_task child agents are not Kanban run owners. "
            "Return findings to the parent agent; the dispatcher worker or an explicitly "
            "configured Kanban orchestrator must perform board mutations.")


def _default_task_id(arg: Any) -> Optional[str]:
    """Resolve ``task_id`` arg or fall back to the env var the dispatcher set."""
    if arg is not None:
        val = str(arg).strip()
        if val:
            return val
    if _is_delegated_child_context():
        return None
    if not _is_dispatcher_owned_worker():
        # A cron job fired in-process from a worker must never inherit the
        # worker's task id as an implicit default.
        return None
    env_tid = os.environ.get("HERMES_KANBAN_TASK")
    if env_tid:
        val = env_tid.strip()
        if val:
            return val
    return None


def _require_task_id(args: dict) -> str:
    """Resolve the target task or reject with a message the caller can act on.

    The env default only exists for a dispatcher-spawned worker; every other
    caller must name a task, so a rejection points at ``kanban_list`` instead of
    an env var a chat caller cannot set (#91431).
    """
    tid = _default_task_id(args.get("task_id"))
    if tid:
        return tid
    if os.environ.get("HERMES_KANBAN_TASK"):
        # Env task present but not usable here (delegate child / cron run beside
        # a worker): it is not this session's to default to.
        raise _Reject(
            "task_id is required: this session does not own the inherited "
            "HERMES_KANBAN_TASK, so it is not a valid default. Pass an explicit "
            "task_id.")
    raise _Reject(
        "task_id is required: this session has no dispatcher-assigned task to "
        "default to. Pass an explicit task_id; discover task ids with kanban_list.")


def _own_task_env(task_id: str, var: str) -> Optional[str]:
    """``$var`` only when this worker OWNS ``task_id`` (not merely inherited it); else None."""
    return os.environ.get(var) if task_id and owned_kanban_task() == task_id else None

def _worker_run_id(task_id: str) -> Optional[int]:
    """This worker's dispatcher run id when it is scoped to task_id."""
    raw = _own_task_env(task_id, "HERMES_KANBAN_RUN_ID")
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def _live_comments_refusal(conn, tid: str, verb: str) -> Optional[str]:
    """Operator comments posted after this worker's run started, refused once into the handback (t_b2884e4e)."""
    from hermes_cli.kanban_live_comments import handback_refusal

    return handback_refusal(conn, tid, _worker_run_id(tid), verb)


def _stamp_worker_session_metadata(task_id: str, metadata: Optional[dict]) -> Optional[dict]:
    """Add trusted worker session id metadata for this worker's own task."""
    if _owned_worker_task_id() != task_id:
        return metadata
    session_id = _current_session_id()
    return {**(metadata or {}), "worker_session_id": session_id} if session_id else metadata


def _reject_inherited_task_mutation(tid: str, env_tid: Optional[str] = None) -> None:
    """Refuse a mutation of the card whose ``HERMES_KANBAN_TASK`` this execution inherited
    without owning it; naming it explicitly must not stand in for the dispatcher's grant."""
    env_tid = env_tid if env_tid is not None else (os.environ.get("HERMES_KANBAN_TASK") or "").strip()
    if env_tid and tid == env_tid and not owned_kanban_task():
        raise _Reject(
            f"refusing to mutate task {tid}: this run inherited it from the Kanban worker that "
            "fired it and does not own it. Report findings in this run's output or file a new "
            "card with kanban_create; only the card's own worker may change it.")


def _enforce_worker_task_ownership(tid: str) -> None:
    """A dispatcher-spawned worker may only mutate its own HERMES_KANBAN_TASK; a
    prompt-injected ``task_id`` must not corrupt sibling/cross-tenant runs.
    Orchestrators (toolset enabled, no env task) legitimately route child tasks.

    Tools like ``kanban_complete`` / ``kanban_block`` / ``kanban_heartbeat`` mutate run-lifecycle state, so
    a buggy or prompt-injected worker that passed an explicit ``task_id`` for some other task could corrupt
    sibling or cross-tenant runs (see #19534).
    """
    env_tid = (os.environ.get("HERMES_KANBAN_TASK") or "").strip()
    if not env_tid:
        # Orchestrator or CLI context — no task-scope restriction.
        return
    if not owned_kanban_task():
        # Presence of HERMES_KANBAN_TASK proves a grant exists in this process TREE,
        # not that it belongs to the reader: children and in-process cron jobs
        # inherit HERMES_KANBAN_*, so ``tid == env_tid`` matches trivially (a nested
        # ``hermes chat`` completed its parent's card, 2026-08-12). Write-side
        # choke point that holds even when a handler is invoked directly.
        raise _Reject(
            f"refusing to mutate {tid}: this process inherited the Kanban environment for "
            f"task {env_tid} but does not own it. Worker authority belongs to the single "
            "dispatcher-spawned process and is not inherited by nested processes, "
            "delegate_task children, or in-process cron jobs. Report results to the owning "
            "worker instead.")
    if tid != env_tid:
        from hermes_cli.kanban_db_board_registry import worker_scope_refusal
        raise _Reject(worker_scope_refusal(env_tid, tid))


def _worker_guard(tool_name: str, args: dict) -> str:
    """Worker mutation preamble, in order: delegate-child rejection, task id
    resolution, task-scope ownership, run-identity proof. Returns the task id.

    A dispatcher-spawned worker (``HERMES_KANBAN_TASK`` set) that cannot name
    its run id is refused on the run-lifecycle mutations: ``expected_run_id=None``
    would silently skip the run-ownership CAS in ``kanban_db`` (``complete_task`` /
    ``block_task`` / ``request_review`` / ``request_changes`` only append
    ``AND current_run_id = ?`` when the value is not ``None``), so an unbound
    stale worker could complete a card a live successor owns. This mirrors
    ``agent/kanban_stop.py``, which already treats an unbound run id as unknown
    and fails closed. CLI / human / orchestrator paths (no ``HERMES_KANBAN_TASK``)
    legitimately pass ``expected_run_id=None`` and are unaffected. Non-lifecycle
    worker tools (heartbeat / attach / attach_url) do not terminate a run and are
    not gated here.
    """
    _reject_delegated_child_mutation(tool_name)
    tid = _require_task_id(args)
    _enforce_worker_task_ownership(tid)
    if (
        tool_name in _RUN_LIFECYCLE_TOOLS
        and owned_kanban_task()
        and _worker_run_id(tid) is None
    ):
        raise _Reject(
            f"{tool_name} refused: this worker cannot resolve its "
            "HERMES_KANBAN_RUN_ID, so it cannot prove ownership of the card's "
            "current run. A stale or unbound worker must not terminate a run a "
            "live successor owns. Re-run through the dispatcher so the run id is "
            "pinned, or use an orchestrator/CLI path that passes an explicit "
            "expected_run_id."
        )
    return tid


def _require_orchestrator_tool(tool_name: str) -> None:
    """The check_fn already hides orchestrator tools from workers; this catches
    a stale registration or test harness routing a worker here anyway."""
    if _owned_worker_task_id():
        raise _Reject(
            f"{tool_name} is orchestrator-only; dispatcher-spawned workers must use "
            "kanban_complete, kanban_request_review, kanban_request_changes, kanban_block, "
            "kanban_heartbeat, or kanban_comment for their assigned task.")


@contextmanager
def _board(board: Optional[str], *, verb: str, card_ids: Iterable[Optional[str]] = (),
           quiet_close: bool = False):
    """``with _board(slug, verb=..., card_ids=...) as (kb, conn)``; lazy import so the module loads
    in non-kanban contexts. The board is resolved by the S7 surface rule
    (``kanban_board_select.resolve_slug``): explicit ``board`` > the worker's DB pin > the card ids
    > refused with the next command. The verb runs inside that board's scope so library callers
    that resolve bare see the board the connection is on. ``quiet_close`` swallows close() errors
    (best-effort bridges)."""
    from hermes_cli import kanban_board_select as kbsel
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    slug = kbsel.resolve_slug(board, verb=verb, card_ids=[str(c) for c in card_ids if c])
    if slug == kb.PINNED_SLUG:  # a pin outside every board's layout: the pin routes the open
        scope, target = contextlib.nullcontext(), None
    else:
        scope, target = kb.scoped_current_board(slug), slug
    with scope:
        conn = kbc.connect(board=target)
        try:
            yield kb, conn
        finally:
            try:
                conn.close()
            except Exception:
                if not quiet_close:
                    raise


def _existing_task(kb, conn, tid: str):
    store = kb.SqliteRecordStore(conn)
    task = store.get_task(tid)
    _check(task is not None, f"task {tid} not found")
    return task


def _ok(**fields: Any) -> str:
    return json.dumps({"ok": True, **fields})


def _ok_landed(kb, conn, tid: str, default_status: str, **extra: Any) -> str:
    """Success payload reporting where the task actually landed (routing may
    not leave it in the requested status)."""
    store = kb.SqliteRecordStore(conn)
    run = store.latest_run(tid)
    landed = store.get_task(tid)
    return _ok(task_id=tid, run_id=run.id if run else None,
               status=landed.status if landed else default_status, **extra)


def _redact(value: Any) -> str:
    return redact_sensitive_text(str(value), force=True)


def _redact_opt(value: Any) -> Any:
    return _redact(value) if value else value


def _redact_metadata(metadata: dict) -> dict:
    """Redact leaf-by-leaf: a whole-JSON pass can eat a string's closing quote and fail to re-parse."""
    from agent.redact_structured import redact_structured
    return redact_structured(metadata)


def _coerce_str_list(value: Any, name: str, what: str, *, strip: bool = False):
    """Accept a single string (convenience) or a list/tuple; with ``strip`` the
    items are stringified, stripped, and empties dropped."""
    if value is None:
        return None
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise _Reject(f"{name} must be a list of {what}, got {type(value).__name__}")
    if strip:
        value = [str(x).strip() for x in value if str(x).strip()]
    return value


def _require_dict_metadata(metadata: Any) -> None:
    _check(metadata is None or isinstance(metadata, dict),
           f"metadata must be an object/dict, got {type(metadata).__name__}")


def _merge_artifacts(metadata: Any, artifacts: list[str]) -> dict:
    """Fold ``artifacts`` into ``metadata["artifacts"]`` (merged with, never overwriting, a
    list the worker passed manually). Artifacts ride inside metadata so the completed-event
    payload needs no DB schema change; the gateway notifier uploads each as an attachment."""
    _require_dict_metadata(metadata)
    metadata = {} if metadata is None else metadata
    existing = metadata.get("artifacts")
    if isinstance(existing, (list, tuple)):
        merged = (str(item).strip() for item in [*existing, *artifacts])
        metadata["artifacts"] = list(dict.fromkeys(s for s in merged if s))
    else:
        metadata["artifacts"] = artifacts
    return metadata


def _require_text(args: dict, name: str, message: Optional[str] = None) -> Any:
    """``args[name]``; rejects when missing or blank."""
    value = args.get(name)
    _check(value and str(value).strip(), message or f"{name} is required")
    return value


_BOOL_WORDS = {"true": True, "1": True, "yes": True, "false": False, "0": False, "no": False}


def _parse_bool_arg(args: dict, name: str) -> bool:
    value = args.get(name)
    if value is None or isinstance(value, bool):
        return bool(value)
    parsed = _BOOL_WORDS.get(str(value).strip().lower())
    _check(parsed is not None, f"{name} must be a boolean or 'true'/'false'")
    assert parsed is not None
    return parsed


def _opt_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    return int(value) if value is not None else default


def _tool_default_priority(conn) -> int:
    """No-priority create through the tool: the live band for a person/operator author (t_febbdb61), else 0."""
    from hermes_cli.kanban_parser import live_band_default
    try:
        return live_band_default(conn, _persisted_identity()) or 0
    except Exception:  # a band read must never fail the create
        return 0


_TASK_FIELDS = tuple(
    "id title body assignee status tenant priority workspace_kind workspace_path created_by "
    "created_at started_at completed_at result current_run_id model_override "
    "provider_override reasoning_effort completion_contract last_failure_error boomerang_wake".split())
_TASK_SUMMARY_FIELDS = tuple(
    "id title assignee status priority tenant workspace_kind workspace_path project_id created_by "
    "created_at started_at completed_at current_run_id model_override provider_override "
    "reasoning_effort".split())
_RUN_FIELDS = tuple("id profile status outcome summary error metadata started_at ended_at".split())
_COMMENT_FIELDS = ("author", "run_id", "session_ref", "body", "created_at")
_EVENT_FIELDS = ("kind", "payload", "created_at", "run_id")
_ATTACHMENT_FIELDS = tuple(
    "id filename content_type size uploaded_by stored_path created_at".split())
_CREATED_FIELDS = ("status", "workspace_kind", "workspace_path", "project_id")


def _fields(obj: Any, names: tuple[str, ...]) -> dict[str, Any]:
    """``{name: getattr(obj, name)}``; every value None when ``obj`` is None."""
    return {n: getattr(obj, n) if obj is not None else None for n in names}


def _task_summary_dict(kb, conn, task) -> dict[str, Any]:
    store = kb.SqliteRecordStore(conn)
    parents = store.parent_ids(task.id)
    children = store.child_ids(task.id)
    return {
        **_fields(task, _TASK_SUMMARY_FIELDS), "parents": parents, "children": children,
        "parent_count": len(parents), "child_count": len(children)}


# --- Goal-mode judge gate ---

_GOAL_MODE_BLOCK_ALLOWED_KINDS = frozenset({"dependency", "needs_input"})


def _goal_judge_available() -> bool:
    """Tool-surface judge availability probe; see ``goals.goal_judge_available``."""
    from hermes_cli.goals import goal_judge_available
    return goal_judge_available()


# Per-tool guidance for a judge rejection: verdict -> message. ``{reason}``/``{tid}`` are filled in.
_GOAL_GATE_MESSAGES = {
    "kanban_complete": {
        "blocked": (
            "Goal completion rejected: judge ruled the goal unachievable — {reason}. The task "
            "will NOT complete silently. Either re-scope the task with kanban_edit, or record "
            "the block with kanban_block and hand the decision to a human / reviewer."),
        "continue": (
            "Goal completion rejected by judge: {reason}. To proceed, either: (1) provide "
            "explicit acceptance evidence in your summary matching the task's criteria, or (2) "
            "create continuation tasks with parents=[{tid}] and keep this task alive.")},
    "kanban_request_review": {
        "blocked": (
            "Goal review handoff rejected: judge ruled the goal unachievable — {reason}. "
            "Record the block with kanban_block instead of requesting review."),
        "continue": (
            "Goal review handoff rejected by judge: {reason}. Provide acceptance evidence "
            "matching the card before requesting review.")}}


def _goal_mode_handoff_rejection(task, evidence: str, *, conn=None, task_id=None,
                                 verdicts: Optional[dict] = None) -> Optional[str]:
    """Tool-surface wiring of the shared goal-mode handoff gate
    (``goals.kanban_handoff_rejection``: judge retries, transient block on a
    judge error for the owning worker, fail-open for operators). The judge is
    wrapped to bind the per-task relay-affinity scope — the gate runs outside
    any agent turn (mirrors kanban_specify, #113669) — and to record the last
    verdict so the caller can pick ``blocked`` vs ``continue`` guidance."""
    from hermes_cli.goals import kanban_handoff_rejection

    def _judge(**kwargs):
        from agent.portal_tags import get_affinity_scope, reset_affinity_scope, set_affinity_scope
        affinity_token = None if get_affinity_scope() else set_affinity_scope(f"kanban:{task_id}")
        try:
            out = judge_goal(**kwargs)
        finally:
            if affinity_token is not None:
                reset_affinity_scope(affinity_token)
        if verdicts is not None:
            verdicts["verdict"] = out[0]
        return out

    return kanban_handoff_rejection(
        task, evidence, conn=conn, task_id=task_id,
        worker_run_id_for=_worker_run_id,
        judge_available=_goal_judge_available,
        judge=_judge,
    )


def _goal_gate(tool_name: str, task, tid: str, evidence: str, *, conn=None) -> None:
    """Goal-mode pre-handoff judge gate: a worker must not complete / request
    review before acceptance criteria are met. ``blocked`` gets its own
    guidance; any other non-``done`` verdict gets the ``continue`` guidance."""
    verdicts: dict = {}
    rejection = _goal_mode_handoff_rejection(
        task, evidence, conn=conn, task_id=tid, verdicts=verdicts)
    if rejection is None:
        return
    key = "blocked" if verdicts.get("verdict") == "blocked" else "continue"
    raise _Reject(_GOAL_GATE_MESSAGES[tool_name][key].format(reason=rejection, tid=tid))


# --- Runtime-activity → board bridges (auto-heartbeat, live comment injection) ---
# The dispatcher watchdog reads ``tasks.last_heartbeat_at``, not the agent's in-process
# activity timestamp, so normal work is mirrored onto the board here (``kanban_heartbeat``
# stays for notes / pre-extending a claim). Best-effort: never raise into the agent loop;
# rate-limited per process (a race costs one harmless extra write); no-op outside a
# dispatcher-spawned worker.

# --------------------------------------------------------------------------- Runtime-activity →
# board-heartbeat bridge (#31752)
# --------------------------------------------------------------------------- When the agent ticks
# ``_touch_activity`` during normal work (between tool calls, mid-stream chunks, etc.), we want the kanban
# board's ``last_heartbeat_at`` columns to reflect that liveness so the dispatcher watchdog (which reads
# ``tasks.last_heartbeat_at``, not the agent's in-process timestamp) doesn't reclaim an actively-running
# worker as stale. The model is not required to call the explicit ``kanban_heartbeat`` tool for this to work
# — that tool stays available for workers that want to attach a note or pre-emptively extend a claim across
# a known-long op. Constraints: - Best-effort: never raise. The agent loop must not care if the bridge fails
# (board missing, DB locked, etc.). - Rate-limited to one DB write per 60s per-process; runtime activity can
# tick on every chunk/tool result and we don't need that resolution. - No-op outside dispatcher-spawned
# worker context (no ``HERMES_KANBAN_TASK``). - No durable note on these auto-heartbeats; that's reserved
# for the explicit tool which carries a model-supplied note.
_AUTO_HEARTBEAT_MIN_INTERVAL_SECONDS = 60.0
# -inf, not 0.0: the limiter compares against time.monotonic(), whose origin is
# host boot on Linux. On a freshly booted host/CI microVM (uptime < interval) a
# 0.0 seed reads as "attempted just now" and silently drops the first write.
_auto_heartbeat_last_attempt: float = float("-inf")
_auto_heartbeat_fence_warned = False


def _throttled(last_attempt: float, now: float, interval: float) -> bool:
    """Whether an attempt at ``last_attempt`` still holds off one at ``now``. ``0.0`` means never
    attempted, not an instant: ``time.monotonic()`` counts from boot, so on a host up for less
    than ``interval`` (a fresh CI VM, a just-booted box) it would swallow the first attempt."""
    return bool(last_attempt) and now - last_attempt < interval


def register_current_worker_from_env() -> bool:
    """Record this worker's pid on its run when the dispatcher died before it could
    (``adopt_worker_pid``). False only when the board says the run was already reclaimed:
    the caller must exit. Anything unreadable (no run id, delegate child, board error)
    lets the worker run, as before."""
    tid = os.environ.get("HERMES_KANBAN_TASK")
    if not tid:
        return True
    run_id = _worker_run_id(tid)
    if run_id is None or _is_delegated_child_context():
        return True
    try:
        from hermes_cli import kanban_db_dispatch as kbd
        with _board(None, verb="worker", card_ids=(tid,), quiet_close=True) as (_kb, conn):
            return kbd.adopt_worker_pid(conn, tid, run_id, os.getpid())
    except Exception:
        logger.debug("kanban worker registration for %s failed", tid, exc_info=True)
        return True


def heartbeat_current_worker_from_env(progress_at: Optional[float] = None) -> bool:
    """Claim extension + board heartbeat for the current worker; True iff both writes
    succeed. ``HERMES_KANBAN_RUN_ID`` pins the run row so a reclaimed stale run is not
    heartbeated; ``HERMES_KANBAN_CLAIM_LOCK`` absent -> default claimer (local workers)."""
    global _auto_heartbeat_last_attempt, _auto_heartbeat_fence_warned
    tid = os.environ.get("HERMES_KANBAN_TASK")
    now = time.monotonic()
    if not tid or _throttled(_auto_heartbeat_last_attempt, now, _AUTO_HEARTBEAT_MIN_INTERVAL_SECONDS):
        return False
    if _is_delegated_child_context():
        # An in-process delegate child's activity is not the worker's liveness; checked before
        # stamping the window so a chatty child cannot starve the worker's own heartbeat.
        return False
    if not _is_dispatcher_owned_worker() and not _delegation_ctx(
            "is_delegated_child_process_context", False):
        # A cron run fired in-process from the worker is not the worker's liveness either.
        return False
    _auto_heartbeat_last_attempt = now
    try:
        from hermes_cli import kanban_db_dispatch as kbd
        with _board(None, verb="worker", card_ids=(tid,), quiet_close=True) as (kb, conn):
            ops: tuple[tuple[str, Callable[[], Any]], ...] = (
                ("heartbeat_claim", lambda: kb.heartbeat_claim(conn, tid, claimer=os.environ.get("HERMES_KANBAN_CLAIM_LOCK"))),
                ("heartbeat_worker", lambda: kbd.heartbeat_worker(
                    conn, tid, note=None, expected_run_id=_worker_run_id(tid), progress_at=progress_at)),
            )
            succeeded = True
            for op, call_op in ops:
                try:
                    succeeded = bool(call_op()) and succeeded
                except PermissionError as exc:
                    # The board fence rejected the worker's own liveness write: this process
                    # inherited HERMES_DELEGATED_CHILD_CONTEXT next to HERMES_KANBAN_TASK, so it is
                    # a delegate descendant, not the dispatcher's worker (kanban_complete refuses
                    # too). Loud once: at DEBUG the board just showed a worker that never beats.
                    succeeded = False
                    if not _auto_heartbeat_fence_warned:
                        _auto_heartbeat_fence_warned = True
                        logger.warning(
                            "kanban auto-heartbeat for task %s refused (%s): this process carries "
                            "HERMES_DELEGATED_CHILD_CONTEXT together with HERMES_KANBAN_TASK, so the board "
                            "treats it as a delegate_task descendant and its claim will not be extended by "
                            "activity. Only the dispatcher's own spawn grants worker scope; do not copy a "
                            "worker's environment into a hand-launched process.", tid, exc)
                except Exception:
                    logger.debug("auto-heartbeat: %s failed", op, exc_info=True)
                    succeeded = False
        return succeeded
    except Exception:
        logger.debug("auto-heartbeat: bridge failed", exc_info=True)
        return False


# Live operator-note injection: poll the task for new comments and steer them in
# OUT-OF-BAND, so a user can talk to a running task without block → comment → unblock.
# Watermarked per task (seeded on first poll: that history is already in the context).
_COMMENT_POLL_MIN_INTERVAL_SECONDS = 6.0
_comment_poll_last_attempt: float = float("-inf")  # see _auto_heartbeat_last_attempt
_comment_watermark: dict[str, int] = {}
# Machine authors whose card comments are status lines or reads for the card OWNER, never an
# instruction to the running worker: they stay on the card (kanban_show) but are not steered in
# as "from the operator" (t_718e6208: a boomerang child's owner read became an unasked gate change
# on t_949dac2e). Worker-addressed automation (fleetreview-route, pr-only-ci-reds, the dispatcher's
# SOFT DEADLINE, kanban-dispatcher collision warnings) and every human/operator author still deliver.
_MIDRUN_SKIP_AUTHORS = frozenset({
    "boomerang-wake", "kanban", "detached-run", "obligations", "review-failsafe", "ci-dead-run",
})
# ``<fleet root>/state/<flag>`` present: deliver machine authors mid-run again (pre-t_718e6208).
MIDRUN_MACHINE_NOTES_FLAG = "kanban-midrun-machine-notes.enabled"


def _skip_midrun_author(author: str) -> bool:
    a = str(author or "").strip().lower()
    if a not in _MIDRUN_SKIP_AUTHORS:
        return False
    try:
        from hermes_constants import get_default_hermes_root
        return not (get_default_hermes_root() / "state" / MIDRUN_MACHINE_NOTES_FLAG).exists()
    except Exception:
        return True


def inject_new_comments_from_env(agent: Any) -> bool:
    """Steer new operator comments on the worker's task into ``agent``; True iff a
    steer was injected; never raises. Own comments (``_persisted_identity``) are skipped."""
    global _comment_poll_last_attempt
    # Operator notes address the dispatcher-owned worker; a delegate_task child sharing
    # this process must neither receive them nor advance the shared watermark (#112817).
    tid = os.environ.get("HERMES_KANBAN_TASK") if _is_dispatcher_owned_worker() else None
    now = time.monotonic()
    if (not tid or agent is None or not hasattr(agent, "steer")
            or _throttled(_comment_poll_last_attempt, now, _COMMENT_POLL_MIN_INTERVAL_SECONDS)):
        return False
    _comment_poll_last_attempt = now
    seen = _comment_watermark.get(tid)
    try:
        with _board(None, verb="worker", card_ids=(tid,), quiet_close=True) as (kb, conn):
            store = kb.SqliteRecordStore(conn)
            rows = store.list_comments_after(tid, after_id=seen or 0)
    except Exception:
        logger.debug("comment-inject: bridge failed", exc_info=True)
        return False
    if seen is None:
        _comment_watermark[tid] = max((c.id for c in rows), default=0)
    if seen is None or not rows:
        return False
    # Advance past everything read (including our own notes) so nothing is re-injected.
    newest = max(c.id for c in rows)
    _comment_watermark[tid] = newest
    # Same resolution the write side used, so a worker skips its OWN comments even
    # when the dispatcher did not pin HERMES_PROFILE (echoed notes would otherwise
    # re-enter the live turn as fake operator steering).
    own = _persisted_identity()
    fresh = [c for c in rows if (c.author or "").strip() != own and (c.body or "").strip()
             and not _skip_midrun_author(c.author)]
    if not fresh:
        return False
    lines = [
        "- " + kb.format_comment_author(
            c.author or "operator", run_id=c.run_id, session_ref=c.session_ref)
        + f": {c.body.strip()}"
        for c in fresh]
    note = ("New note" + ("s" if len(fresh) > 1 else "")
            + " on your kanban task from the operator (delivered mid-run). "
            + "Take it into account for the work you're doing right now:\n" + "\n".join(lines))
    try:
        accepted = bool(agent.steer(note))
    except Exception:
        logger.debug("comment-inject: steer failed", exc_info=True)
        accepted = False
    if not accepted and _comment_watermark.get(tid) == newest:
        # Refused (steering is closed between turns since #575): re-read these rows next poll,
        # unless another poll has moved the watermark since (it would re-deliver its notes).
        _comment_watermark[tid] = seen
    return accepted


# --- Handlers ---

_SHOW_MAX_RUNS = 10            # newest N runs, newest first
_SHOW_MAX_EVENTS = 50
_SHOW_MAX_COMMENTS = 30
_SHOW_FIELD_CHARS = 4_000      # per run summary/error/metadata
_SHOW_COMMENT_CHARS = 2_000
_SHOW_EVENT_PAYLOAD_CHARS = 1_000
_SHOW_REVIEW_CHARS = 16_000    # the newest review is shown in full up to this
# Whole-response target, well under the 100K spill threshold: a card read must never spill, or a
# remote worker sees only a preview and misses its review (t_ad44f109).
_SHOW_BUDGET_CHARS = 60_000


def _cap_text(value: Any, limit: int) -> Any:
    if not isinstance(value, str) or len(value) <= limit:
        return value
    return value[:limit] + f"… [truncated, {len(value) - limit} chars omitted]"


def _cap_jsonish(value: Any, limit: int) -> Any:
    """Keep a JSON value as-is when its serialization fits, else a truncated string of it."""
    if value is None:
        return None
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(value)
    return value if len(text) <= limit else _cap_text(text, limit)


def _latest_review(kb, conn, tid: str, runs: list) -> Optional[dict[str, Any]]:
    """The newest ``changes_requested`` run, in full, with its reviewer and whether a later handback
    already answered it. Rendered FIRST so it never sits behind the card's history."""
    store = kb.SqliteRecordStore(conn)
    reviewed = [r for r in runs if r.outcome == "changes_requested"]
    if not reviewed:
        return None
    run = reviewed[-1]
    reviewer = None
    for event in reversed(store.list_events(tid)):
        if event.kind == "changes_requested" and event.run_id == run.id:
            reviewer = (event.payload or {}).get("reviewer") if isinstance(event.payload, dict) else None
            break
    later = [r for r in runs if (r.started_at or 0, r.id) > (run.started_at or 0, run.id)
             and r.outcome == "review_requested"]
    return {"run_id": run.id, "profile": run.profile, "reviewer": reviewer, "ended_at": run.ended_at,
            "answered_by_later_handback": bool(later),
            "summary": _cap_text(run.summary, _SHOW_REVIEW_CHARS)}


def _cap_context(ctx: str, limit: int, spans: Optional[dict] = None) -> str:
    """Cut the worker context to ``limit`` (t_5949eafd). The header+body (``spans["head"]``) and the
    one current send-back (``spans["sendback"]``, char offsets from build_worker_context) are never
    cut; the history between them gives way first, then what follows."""
    spans = spans or {}
    if "head" not in spans and "sendback" not in spans:
        return _cap_text(ctx, limit)
    h_end = spans.get("head", (0, 0))[1]
    start, end = spans.get("sendback", (len(ctx), len(ctx)))
    head, keep = ctx[:h_end], ctx[start:end]
    mid, post = ctx[h_end:start], ctx[end:]
    room = max(0, limit - len(head) - len(keep))
    mid_k = _cap_text(mid, max(room // 2, room - len(post)))
    post_k = _cap_text(post, max(0, room - len(mid_k)))
    return head + mid_k + keep + post_k


def _bounded_show(out: dict[str, Any], spans: Optional[dict] = None) -> dict[str, Any]:
    """Shrink the history lists, oldest entries first, until the response fits the budget."""
    def size() -> int:
        return len(json.dumps(out, ensure_ascii=False, default=str))
    omitted = out.setdefault("omitted", {})
    for key, floor in (("events", 5), ("runs", 2), ("comments", 5)):
        while size() > _SHOW_BUDGET_CHARS and len(out[key]) > floor:
            drop = max(1, len(out[key]) // 2)
            # runs are newest-first; events/comments chronological (oldest first).
            out[key] = out[key][:-drop] if key == "runs" else out[key][drop:]
            omitted[key] = omitted.get(key, 0) + drop
    if size() > _SHOW_BUDGET_CHARS:
        excess = size() - _SHOW_BUDGET_CHARS
        ctx = out.get("worker_context") or ""
        out["worker_context"] = _cap_context(ctx, max(4_000, len(ctx) - excess - 200), spans)
    if not omitted:
        out.pop("omitted")
    return out


def _recovered_show(args: dict, tid: str, *, missing_row=False):
    from hermes_cli import kanban_board_select as kbsel, kanban_db as kb

    if not kb.linear_backend_configured():
        return None
    from hermes_cli import kanban_linear_recovery as recovery, kanban_linear_show as kls

    try:
        slug, staged_only = recovery.resolve_show(args.get("board"), tid)
    except kbsel.BoardNotFound:
        slug = kbsel.resolve_selector(args.get("board"))
        if not slug or kb.raw_db_pin():
            raise
        reader = recovery.show_reader(slug)
        if reader is None:
            raise
        return kls.worker_show({**args, "board": None}, tid, reader)
    if not (missing_row or staged_only) and kb.kanban_db_path(slug).exists():
        return None
    reader = recovery.show_reader(slug)
    if reader is not None:
        return kls.worker_show({**args, "board": None}, tid, reader)
    if staged_only:
        _check(False, f"task {tid} not found in recovery cache")
    return None


def _no_task_orientation() -> str:
    """The answer to a bare ``kanban_show`` with no task in scope: the caller asked "what should I
    be looking at". A chat profile cannot set HERMES_KANBAN_TASK, so an error naming the env var is
    a dead end (#91431)."""
    return json.dumps({
        "current_task": None,
        "hint": (
            "No dispatcher-assigned task in this session, so there is no "
            "task to show by default. Call kanban_list to see task ids on "
            "the board, then kanban_show(task_id=<id>) for full state."),
    })


def _with_recovery_show(show):
    @functools.wraps(show)
    def handle(args, *, stage_reader=None, **kw):
        tid = _default_task_id(args.get("task_id"))
        if not tid:
            return _no_task_orientation()
        if stage_reader is not None:
            from hermes_cli import kanban_linear_show as kls

            return kls.worker_show(args, tid, stage_reader)
        recovered = _recovered_show(args, tid)
        if recovered is not None:
            return recovered
        try:
            return show(args, **kw)
        except _Reject:
            recovered = _recovered_show(args, tid, missing_row=True)
            if recovered is not None:
                return recovered
            raise

    return handle


@_kanban_handler("kanban_show")
@_with_recovery_show
def _handle_show(args: dict, **kw) -> str:
    """Task state, bounded: newest review first, then the row, links, the newest comments, events
    and runs (newest first), and the worker context. Full history via ``hermes kanban show``.
    ``stage_reader`` (in-process callers only, never a tool argument) serves the card from a Linear
    stage and returns before any board, archive or run-context access: ``kanban_linear_show``."""
    from hermes_cli.kanban_artifact_pointer import read as _read_pointer

    tid = _require_task_id(args)
    with _board(args.get("board"), verb="show", card_ids=(tid,)) as (kb, conn):
        store = kb.SqliteRecordStore(conn)
        task = _existing_task(kb, conn, tid)
        runs = store.list_runs(tid)
        comments = store.list_comments(tid)
        events = store.list_events(tid)
        spans: dict = {}
        out: dict[str, Any] = {
            "latest_review": _latest_review(kb, conn, tid, runs),
            "task": {**_fields(task, _TASK_FIELDS), **klh.field(klh.holds(conn, [task]).get(tid)),
                     "artifact_pointer": _read_pointer(getattr(task, "artifact_pointer", None))},
            "parents": store.parent_ids(tid),
            # Non-terminal parents; on a running card this means the dependency
            # gate is not holding it and kanban_complete will refuse.
            "unsatisfied_parents": [
                {"id": pid, "status": status} for pid, status in store.unsatisfied_parents(tid)],
            "children": store.child_ids(tid),
            "parent_links": [{"id": pid, "kind": kind} for pid, kind in store.parent_links(tid)],
            "child_links": [{"id": cid, "kind": kind} for cid, kind in store.child_links(tid)],
            "comments": [
                {**_fields(c, _COMMENT_FIELDS), "body": _cap_text(c.body, _SHOW_COMMENT_CHARS),
                 "author_display": kb.format_comment_author(
                     c.author, run_id=c.run_id, session_ref=c.session_ref)}
                for c in comments[-_SHOW_MAX_COMMENTS:]],
            "events": [{**_fields(e, _EVENT_FIELDS),
                        "payload": _cap_jsonish(e.payload, _SHOW_EVENT_PAYLOAD_CHARS)}
                       for e in events[-_SHOW_MAX_EVENTS:]],
            "runs": [{**_fields(r, _RUN_FIELDS),
                      "summary": _cap_text(r.summary, _SHOW_FIELD_CHARS),
                      "error": _cap_text(r.error, _SHOW_FIELD_CHARS),
                      "metadata": _cap_jsonish(r.metadata, _SHOW_FIELD_CHARS)}
                     for r in reversed(runs[-_SHOW_MAX_RUNS:])],
            "runs_order": "newest_first",
            # Same string build_worker_context hands the dispatcher at spawn time.
            "worker_context": _worker_context_or_error(kb, conn, tid, spans)}
        omitted = {k: n for k, n in (("comments", len(comments) - _SHOW_MAX_COMMENTS),
                                     ("events", len(events) - _SHOW_MAX_EVENTS),
                                     ("runs", len(runs) - _SHOW_MAX_RUNS)) if n > 0}
        if omitted:
            out["omitted"] = omitted
        # Rows the fleet retention job moved to kanban-archive.db (t_d1b5fc83): counts + the newest of each,
        # capped like the live rows; every archived row is in ``hermes kanban show``.
        from hermes_cli import kanban_archive_read as kar

        arch = kar.archived_rows(conn, tid, live_comment_ids=[c.id for c in comments],   # live read first
                                 live_run_ids=[r.id for r in runs])
        if kar.present(arch):
            c_last = arch["comments"][-1] if arch["comments"] else None
            r_last = arch["runs"][-1] if arch["runs"] else None
            out["archived"] = {
                "comments": len(arch["comments"]), "runs": len(arch["runs"]),
                "newest_comment": c_last and {**c_last, "body": _cap_text(c_last["body"], _SHOW_COMMENT_CHARS)},
                "newest_run": r_last and {**r_last, "summary": _cap_text(r_last["summary"], _SHOW_FIELD_CHARS),
                                          "error": _cap_text(r_last["error"], _SHOW_FIELD_CHARS)},
                "note": "moved to %s; full text: hermes kanban show %s" % (kar.ARCHIVE_NAME, tid),
                **({"error": arch["error"]} if arch.get("error") else {})}
        _bounded_show(out, spans)
        result = json.dumps(out, ensure_ascii=False, default=str)
        run_id = _worker_run_id(tid)
        if run_id is not None:
            from hermes_cli.kanban_live_comments import record_context

            # The structured comment list is a suffix after both caps. Only credit
            # intact bodies there; the separately rendered context can be clipped.
            visible = out["comments"]
            intact_ids = {c.id for c, rendered in zip(comments[len(comments) - len(visible):], visible)
                          if c.body == rendered["body"]}
            record_context(conn, tid, run_id, comments, intact_ids)
        return result


def _worker_context_or_error(kb, conn, tid: str, spans: Optional[dict] = None) -> str:
    """An unreadable kanban-archive.db is named in place of the context, never rendered as less history."""
    from hermes_cli import kanban_archive_read as kar

    store = kb.SqliteRecordStore(conn)
    try:
        return store.build_worker_context(tid, spans)
    except kar.ArchiveUnreadable as exc:
        return "worker context unavailable: archived history unreadable (%s)" % exc


@_kanban_handler("kanban_list")
def _handle_list(args: dict, **kw) -> str:
    """Task summaries with the same core filters as the CLI."""
    _require_orchestrator_tool("kanban_list")
    include_archived = _parse_bool_arg(args, "include_archived")
    flat = _parse_bool_arg(args, "all")
    limit = args.get("limit")
    try:
        limit = KANBAN_LIST_DEFAULT_LIMIT if limit is None else int(limit)
    except (TypeError, ValueError):
        return tool_error("limit must be an integer")
    _check(limit >= 1, "limit must be >= 1")
    _check(limit <= KANBAN_LIST_MAX_LIMIT, f"limit must be <= {KANBAN_LIST_MAX_LIMIT}")
    with _board(args.get("board"), verb="list", card_ids=()) as (kb, conn):
        # Match CLI list: dependencies cleared since the last dispatcher tick
        # should be visible to orchestrators immediately.
        store = kb.SqliteRecordStore(conn)
        promoted = store.recompute_ready()
        # One extra row lets the output report truncation without dumping the board.
        rows = store.list_tasks(
            assignee=args.get("assignee"), status=args.get("status"),
            tenant=args.get("tenant"), include_archived=include_archived, limit=limit + 1)
        truncated = len(rows) > limit
        tasks = rows[:limit]
        held = klh.holds(conn, tasks)
        # Session-first view (same rule as ``hermes kanban list``): when the
        # caller has a session, only THIS session's cards come back in full;
        # every other session's card collapses to id/status/title.
        # ``all=true`` restores the flat view.
        grouped, home, mine = {}, frozenset(), tasks
        if not flat:
            from agent.subagents.background import _current_origin_session_id

            for sid in (_current_origin_session_id(), _current_session_id()):
                home |= kb.home_ids(sid)
        if home:
            mine = [t for t in tasks if t.session_id and t.session_id in home]
            others = [t for t in tasks if not (t.session_id and t.session_id in home)]
            grouped = {
                "grouped": True,
                "this_session_count": len(mine),
                "other_sessions": [
                    {"id": t.id, "status": t.status, "title": t.title,
                     **({"unhomed": True} if getattr(t, "unhomed", False) else {}), **klh.field(held.get(t.id))}
                    for t in others],
                "other_sessions_note": (
                    "not yours: comment, don't act (foreign_ok/--takeover "
                    "REASON to act; all=true for the flat view)"),
            }
        summaries = [{**_task_summary_dict(kb, conn, t), **klh.field(held.get(t.id))} for t in mine]
        return json.dumps({
            "tasks": summaries,
            **grouped,
            "count": len(tasks), "limit": limit, "truncated": truncated,
            "next_limit": (min(limit * 2, KANBAN_LIST_MAX_LIMIT)
                           if truncated and limit < KANBAN_LIST_MAX_LIMIT else None),
            "promoted": promoted})


def _survivor_claims(value: Any, name: str) -> Any:
    """``survivor_pr`` / ``survivor_ref``: a string, or a list of repository-qualified
    claims (``<workspace-relative-repo>=owner/repo#123``) — a multi-repository loss needs
    one claim PER vanished repository. All-blank normalizes to None, never ``[""]``: an
    empty claim must not reach the verifier as a survivor the operator never made."""
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, (list, tuple)):
        claims = []
        for index, item in enumerate(value):
            _check(isinstance(item, str),
                   f"{name} must be a string or a list of strings; "
                   f"element {index} is {type(item).__name__}")
            if item.strip():
                claims.append(item.strip())
        return claims or None
    raise _Reject(f"{name} must be a string or a list of strings, got {type(value).__name__}")


@_kanban_handler("kanban_complete")
def _handle_complete(args: dict, **kw) -> str:
    """Mark the current task done with a structured handoff."""
    tid = _worker_guard("kanban_complete", args)
    summary = _redact_opt(args.get("summary"))
    result = _redact_opt(args.get("result"))
    metadata = args.get("metadata")
    if isinstance(metadata, dict):
        metadata = _redact_metadata(metadata)
    created_cards = _coerce_str_list(
        args.get("created_cards"), "created_cards", "task ids", strip=True)
    artifacts = _coerce_str_list(args.get("artifacts"), "artifacts", "file paths", strip=True)
    if artifacts:
        metadata = _merge_artifacts(metadata, artifacts)
    superseded_by = args.get("superseded_by")
    _check(superseded_by is None or isinstance(superseded_by, str),
           f"superseded_by must be a string, got {type(superseded_by).__name__}")
    superseded_by = _redact_opt(superseded_by)
    draft_ok = args.get("draft_ok")
    _check(draft_ok is None or isinstance(draft_ok, str),
           f"draft_ok must be a string reason, got {type(draft_ok).__name__}")
    draft_ok = _redact_opt(draft_ok)
    draft_kind = args.get("draft_kind")
    _check(draft_kind is None or draft_kind in ("merge_hold", "keep_draft"),
           f"draft_kind must be 'merge_hold' or 'keep_draft', got {draft_kind!r}")
    _check(summary or result or superseded_by is not None,
           "provide at least one of: summary (preferred), result — or "
           "superseded_by if the card's premise was already satisfied elsewhere")
    _require_dict_metadata(metadata)
    metadata = _stamp_worker_session_metadata(tid, metadata)
    survivor_pr = _survivor_claims(args.get("survivor_pr"), "survivor_pr")
    survivor_ref = _survivor_claims(args.get("survivor_ref"), "survivor_ref")
    with _board(args.get("board"), verb="complete", card_ids=(tid,)) as (kb, conn):
        # Goal-mode pre-completion judge gate (Issue #38367). Prevent workers from bypassing the auxiliary
        # judge by calling kanban_complete before acceptance criteria are met. Only enforce when a judge is
        # actually reachable — see _goal_judge_available for why an unavailable judge fails open.
        refusal = _live_comments_refusal(conn, tid, "kanban_complete")
        if refusal:
            return tool_error(refusal)
        store = kb.SqliteRecordStore(conn)
        task = store.get_task(tid)
        # A superseded close asserts the card's premise no longer holds — there is
        # no work for the judge to grade, and gating it would put the worker
        # straight back in the "no honest verb, exit silently" trap.
        if superseded_by is None:
            _goal_gate("kanban_complete", task, tid, (summary or result or "").strip(), conn=conn)
        try:
            ok = store.complete_task(
                tid, result=result, summary=summary, metadata=metadata,
                created_cards=created_cards, expected_run_id=_worker_run_id(tid),
                survivor_pr=survivor_pr, survivor_ref=survivor_ref,
                superseded_by=superseded_by, draft_ok=draft_ok, draft_kind=draft_kind,
                scheduled_ok=True)
        except kb.EmptyDraftOverrideError as draft_err:
            return tool_error(f"kanban_complete blocked: {draft_err}.")
        except kb.EmptySupersedeError as supersede_err:
            # Gate runs before any write, so nothing was mutated; say so or the
            # model reads a tool_error as terminal and blocks.
            return tool_error(
                f"kanban_complete blocked: {supersede_err}. Your task is still in-flight "
                f"(no state change). Retry with a short (<=500 chars), non-empty superseded_by naming what "
                f"satisfied the premise.")
        except kb.ArtifactPreservationError as artifact_err:
            # Structured rejection — surface the phantom ids so the worker can retry with a corrected list
            # or drop the field. Audit event already landed in the DB. The task itself was NOT mutated (the
            # gate runs before the write txn), so the worker can simply call kanban_complete again. Spell
            # that out — without it the model often interprets a tool_error as a terminal failure and either
            # blocks or crashes the run instead of retrying. See #22923.
            return tool_error(
                f"kanban_complete could not preserve the declared artifacts: {artifact_err}. "
                f"Your task is still in-flight and its scratch workspace was kept. Fix the "
                f"artifact path or storage error, then retry kanban_complete with the same "
                f"handoff.")
        except kb.LiveClaimError as claim_err:
            # Env-less caller (orchestrator, another session) on a card a dispatcher
            # worker is executing: refusing here is what keeps that worker's run open.
            return tool_error(
                f"kanban_complete refused: {claim_err}. Nothing changed. Wait for the worker "
                f"to finish, or an operator can run `hermes kanban complete --force {tid}`.")
        except kb.HallucinatedCardsError as hall_err:
            # The gate runs before the write txn, so the task was NOT mutated;
            # say so explicitly or the model treats the error as terminal and
            # blocks/crashes instead of retrying. Audit event already landed.
            return tool_error(
                f"kanban_complete blocked: the following created_cards do not exist or were not "
                f"created by this worker: {', '.join(hall_err.phantom)}. Your task is still "
                f"in-flight (no state change). Retry kanban_complete with the same "
                f"summary/metadata and either drop these ids from created_cards, or pass "
                f"created_cards=[] to skip the card-claim check entirely.")
        except kb.EmptyCompletionError as empty_err:
            # Same shape as the card gate: nothing was mutated, the audit event
            # already landed; the worker retries with evidence instead of stalling.
            return tool_error(
                f"kanban_complete blocked: {empty_err}. Your task is still in-flight (no state "
                f"change). Retry kanban_complete with a non-empty summary or result describing "
                f"what was done.")
        task = store.get_task(tid)
        if not ok:
            # complete_task reports every refusal as bare False; a reopened or
            # never-finished parent is the actionable one. Name the blockers so
            # the worker/operator completes the parents instead of re-running.
            blockers = store.unsatisfied_parents(tid)
            if blockers:
                detail = ", ".join(f"{pid} ({status})" for pid, status in blockers)
                raise _Reject(
                    f"could not complete {tid}: unsatisfied parent dependencies: "
                    f"{detail}; complete the parents first (done or archived)")
            _check(False, (task.last_failure_error if task else None) or
                   f"could not complete {tid}: "
                   f"{store.explain_complete_refusal(tid, expected_run_id=_worker_run_id(tid))}")
        from hermes_cli import kanban_handback_new_head as _nh
        # From THIS run's ended row, before the card's status: a successor can be claimed or reach
        # review right after a bounce (Prism bec5d5358114, 35bc66834b1d). t_f716021d: NOT a handback.
        receipt = _nh.bounce_receipt(conn, tid, _worker_run_id(tid))
        if receipt is not None:
            return _ok(**receipt)
        run = store.latest_run(tid)
        if getattr(task, "status", None) == "review":
            return _ok(
                task_id=tid, run_id=run.id if run else None, status="review",
                note=("auto-routed to review: the handoff names a PR that is still OPEN; "
                      "the card is NOT done and dependants stay gated"))
        # Artifact staging is atomic with the completion write, so a worker that
        # read `kanban_attachments` before completing saw an empty list and has
        # no way to observe what its completion just registered (#117360).
        # Report the card's durable attachment set in the result.
        return _ok(task_id=tid, run_id=run.id if run else None,
                   attachments=[
                       _fields(a, _ATTACHMENT_FIELDS)
                       for a in store.list_attachments(tid)])


@_kanban_handler("kanban_block")
def _handle_block(args: dict, **kw) -> str:
    """Transition the task to blocked with a reason a human will read."""
    tid = _worker_guard("kanban_block", args)
    reason = _redact(
        _require_text(args, "reason", "reason is required — explain what input you need"))
    kind = args.get("kind")
    until_raw = args.get("until")
    with _board(args.get("board"), verb="block", card_ids=(tid,)) as (kb, conn):
        store = kb.SqliteRecordStore(conn)
        _check(kind is None or kind in kb.VALID_BLOCK_KINDS,
               f"kind must be one of {sorted(kb.VALID_BLOCK_KINDS)} (or omit it)")
        from hermes_cli import kanban_human_ask
        ask_refusal = kanban_human_ask.refusal(kind, reason)
        _check(ask_refusal is None, ask_refusal or "")
        until = None
        if until_raw not in (None, ""):
            try:
                until = kb.parse_wake_at(str(until_raw))
            except ValueError:
                raise _Reject(f"invalid until {until_raw!r} (+<N>[smhd], epoch seconds or ISO-8601)")
        # The goal loop treats ANY blocked status as terminal, so kanban_block
        # would be an escape hatch around the completion judge: goal_mode tasks
        # may only block on genuine external blockers.
        # Goal-mode block gate (Issue #38696, sibling of the kanban_complete judge gate in #38367).
        # kanban_block is a second exit path out of the goal loop — run_kanban_goal_loop() treats ANY
        # `blocked` status as terminal, identically to `done`, regardless of kind. Without this, a worker
        # that learns kanban_complete is gated can just call kanban_block(reason="anything") to escape the
        # loop instead. Restrict goal_mode tasks to the kinds that represent a genuine external blocker the
        # worker cannot resolve itself; `capability` and `transient` (or an unset kind) route back through
        # kanban_complete, which the judge now gates.
        task = store.get_task(tid)
        _check(not (task and task.goal_mode and kind not in _GOAL_MODE_BLOCK_ALLOWED_KINDS),
               f"goal_mode tasks can only block with kind in "
               f"{sorted(_GOAL_MODE_BLOCK_ALLOWED_KINDS)} (got {kind!r}). If the task is actually "
               f"finished or cannot proceed for another reason, call kanban_complete instead — "
               f"the completion judge will evaluate it.")
        try:
            ok = store.block_task(tid, reason=reason, kind=kind,
                                  expected_run_id=_worker_run_id(tid), until=until)
        except kb.BlockRefused as exc:
            raise _Reject(str(exc))
        _check(ok, f"could not block {tid} (unknown id or not in running/ready)")
        landed = store.get_task(tid)
        extra: dict = {"block_kind": landed.block_kind}
        if landed.status == "scheduled":
            extra["until"] = landed.next_eligible_at
            extra["note"] = kb.format_deferred_until(landed.next_eligible_at)
        return _ok_landed(kb, conn, tid, "blocked", **extra)


@_kanban_handler("kanban_schedule")
def _handle_schedule(args: dict, **kw) -> str:
    """Park the current task until its ``SCHEDULED_UNTIL=`` wake time (or its event gate)."""
    tid = _worker_guard("kanban_schedule", args)
    raw_reason = args.get("reason")
    _check(raw_reason is None or isinstance(raw_reason, str), "reason must be a string")
    reason = _redact(raw_reason.strip()) if raw_reason and raw_reason.strip() else None
    until = args.get("until")
    _check(until is None or isinstance(until, str), "until must be a string")
    until = (until or "").strip()
    with _board(args.get("board"), verb="schedule", card_ids=(tid,)) as (kb, conn):
        store = kb.SqliteRecordStore(conn)
        # The goal loop treats ``scheduled`` as terminal like ``blocked``, so
        # parking would bypass the completion judge (see kanban_block, #38696).
        task = store.get_task(tid)
        _check(not (task and task.goal_mode),
               "goal_mode tasks cannot be scheduled: use kanban_block with kind "
               f"in {sorted(_GOAL_MODE_BLOCK_ALLOWED_KINDS)} for a genuine external "
               "blocker, or kanban_complete so the completion judge can evaluate it.")
        # ``schedule_task`` refuses a park nothing would wake (t_6915068e), so the marker the
        # schema asks for becomes the card's timed wake instead of free text. ``until`` is upstream's
        # spelling of the same wake: one stored time, one waker (parity ruling R3-6).
        marker = re.search(r"\bSCHEDULED_UNTIL=(\S+)", reason or "")
        stamp = until or (marker.group(1) if marker else "")
        try:
            wake_at = kb.parse_wake_at(stamp) if stamp else None
        except ValueError:
            raise _Reject(f"unparseable until {until!r} (ISO-8601 or epoch seconds)" if until else
                          f"invalid SCHEDULED_UNTIL={stamp!r} (ISO-8601 or epoch seconds)")
        ok = store.schedule_task(
            tid, reason=reason, expected_run_id=_worker_run_id(tid), wake_at=wake_at)
        _check(ok, f"could not schedule {tid} (unknown id or not in todo/ready/running/blocked/review)")
        return _ok_landed(kb, conn, tid, "scheduled", reason=reason)


@_kanban_handler("kanban_request_review")
def _handle_request_review(args: dict, **kw) -> str:
    """Move implementation into the first-class review phase."""
    tid = _worker_guard("kanban_request_review", args)
    summary = _redact(_require_text(
        args, "summary", "summary is required — describe what was implemented and how it "
        "was verified so the reviewer has context"))
    metadata = args.get("metadata")
    _require_dict_metadata(metadata)
    if metadata is not None:
        metadata = _redact_metadata(metadata)
    artifacts = _coerce_str_list(args.get("artifacts"), "artifacts", "file paths", strip=True)
    if artifacts:
        metadata = _merge_artifacts(metadata, artifacts)
    metadata = _stamp_worker_session_metadata(tid, metadata)
    # Reviewer is model-supplied free text stored durably on the event payload.
    reviewer = _redact_opt(args.get("reviewer") or None)
    if reviewer:
        from hermes_cli.kanban_db import is_human_reviewer
        from hermes_cli.profiles import list_profile_names, profile_exists

        # A non-profile reviewer would park the card in `review` on an assignee
        # the dispatcher can never spawn (#106163); 'human' does so on purpose.
        _check(is_human_reviewer(reviewer) or profile_exists(reviewer),
               f"reviewer profile {reviewer!r} is not installed. "
               f"Installed profiles: {', '.join(list_profile_names())}; "
               "or 'human' / 'human:<name>' for a human reviewer")
    with _board(args.get("board"), verb="request-review", card_ids=(tid,)) as (kb, conn):
        refusal = _live_comments_refusal(conn, tid, "kanban_request_review")
        if refusal:
            return tool_error(refusal)
        store = kb.SqliteRecordStore(conn)
        _goal_gate("kanban_request_review", store.get_task(tid), tid, summary, conn=conn)
        try:
            ok, fail_reason = store.request_review(
                tid, summary=summary, metadata=metadata, reviewer=reviewer,
                expected_run_id=_worker_run_id(tid), with_reason=True)
        except kb.ArtifactPreservationError as artifact_err:
            # Same contract as kanban_complete (#22923): the transition rolled
            # back, the task is untouched and retryable — say so explicitly or
            # the model treats the tool_error as terminal.
            return tool_error(
                f"kanban_request_review could not preserve the declared artifacts: {artifact_err}. "
                f"Your task is still in-flight (no state change) and its scratch workspace was "
                f"kept. Fix the artifact path or storage error, then retry "
                f"kanban_request_review with the same handoff.")
        _check(ok, f"could not request review for {tid}: "
                   f"{fail_reason or 'unknown id or not in running/ready'}")
        # This invocation's own bounce, never a re-read: a successor may already hold the card
        # (Prism 42d6d2f869f5, 4b395dc75349; the same receipt _handle_complete returns).
        from hermes_cli import kanban_handback_new_head as _nh
        receipt = _nh.bounce_receipt(conn, tid, _worker_run_id(tid))
        if receipt is not None:
            return _ok(**receipt)
        return _ok_landed(kb, conn, tid, "review")


@_kanban_handler("kanban_request_changes")
def _handle_request_changes(args: dict, **kw) -> str:
    """Return a reviewer-owned running task to its implementer."""
    tid = _worker_guard("kanban_request_changes", args)
    reason = _redact(
        _require_text(args, "reason", "reason is required — describe the changes needed"))
    coverage = args.get("coverage")
    if isinstance(coverage, dict):
        coverage = json.dumps(coverage)
    elif coverage is not None:
        coverage = str(coverage)
    with _board(args.get("board"), verb="request-changes", card_ids=(tid,)) as (kb, conn):
        store = kb.SqliteRecordStore(conn)
        worker_run = _worker_run_id(tid)
        parked_session = None
        if worker_run is None:
            task = store.get_task(tid)
            if task is not None and task.status == "review":
                # Same provenance rule as the CLI (``_cmd_request_changes``): only a session that
                # could hold a human-lane review claim may open one. Sessionless callers, cron jobs
                # and delegate children are refused (FleetReview #1081).
                from hermes_cli.kanban import _operator_review_session_ref

                parked_session = _operator_review_session_ref()
                _check(parked_session is not None,
                       f"could not request changes for {tid}: this caller cannot hold a "
                       f"human-lane review claim (no bindable chat session; cron jobs and "
                       f"delegate children are refused)")
        ok, detail = store.request_changes(
            tid, reason=reason, expected_run_id=worker_run,
            # A non-worker reviewer (human-lane orchestrator) on a parked review card
            # opens the review run as itself, atomically. Gateway sessions carry no
            # worker marker: fall back to the active profile, never a literal that
            # misattributes the verdict.
            claimer=_caller_profile() or "reviewer",
            coverage=coverage, session_ref=parked_session,
            merge_main=_parse_bool_arg(args, "merge_main"), answer_ok=_parse_bool_arg(args, "answer_ok"))
        _check(ok, f"could not request changes for {tid}: {detail or 'invalid review state'}")
        return _ok_landed(kb, conn, tid, "ready", implementer=detail)


@_kanban_handler("kanban_heartbeat")
def _handle_heartbeat(args: dict, **kw) -> str:
    """Signal liveness: extend the claim TTL AND record a heartbeat event.
    Without the claim half, a worker blocked in one long tool call would still
    be reclaimed by ``release_stale_claims``."""
    tid = _worker_guard("kanban_heartbeat", args)
    from hermes_cli import kanban_db_dispatch as kbd
    with _board(args.get("board"), verb="heartbeat", card_ids=(tid,)) as (kb, conn):
        # The dispatcher pins HERMES_KANBAN_CLAIM_LOCK at spawn; the default
        # claimer covers locally-driven workers that bypassed the dispatcher.
        kb.heartbeat_claim(conn, tid, claimer=os.environ.get("HERMES_KANBAN_CLAIM_LOCK"))
        ok = kbd.heartbeat_worker(
            conn, tid, note=args.get("note"), expected_run_id=_worker_run_id(tid))
        _check(ok, f"could not heartbeat {tid} (unknown id or not running)")
        return _ok(task_id=tid)


@_kanban_handler("kanban_comment")
def _handle_comment(args: dict, **kw) -> str:
    """Append a comment to a task's thread."""
    _reject_delegated_child_mutation("kanban_comment")
    tid = args.get("task_id")
    if not tid:
        # A comment writes to the board, so a bare call must stay an error — but
        # point at kanban_list, not an env var a chat caller cannot set (#91431).
        raise _Reject(
            "task_id is required: comments are per-task and this session has no "
            "dispatcher-assigned task to default to. Discover task ids with "
            "kanban_list, or pass the task id you mean.")
    _reject_inherited_task_mutation(str(tid))
    body = _redact(_require_text(args, "body"))
    # Author comes from the worker's runtime identity (``_persisted_identity``), never
    # caller args: comments are injected into future workers' system prompts, so an
    # args["author"] override could forge a directive from ``hermes-system``.
    # Cross-task commenting stays unrestricted — it is the handoff channel between tasks.
    # Comments are injected into the next worker's system prompt by ``build_worker_context`` as
    # ``**{author}** (timestamp): {body}`` — accepting an ``args["author"]`` override let a worker forge a
    # comment from an authoritative-looking name like ``hermes-system`` and poison the future-worker context
    # with what reads as a system directive. See #19713.
    author = _persisted_identity()
    # ``run_id`` / ``session_ref`` follow the same rule: ``safe_comment_provenance``
    # (env + session contextvar), so a model cannot attribute its write to a
    # different run or session; the DB write path re-validates their shape.
    run_id, session_ref = safe_comment_provenance(str(tid))
    with _board(args.get("board"), verb="comment", card_ids=(tid,)) as (kb, conn):
        store = kb.SqliteRecordStore(conn)
        cid = store.add_comment(
            tid, author=author, body=str(body), run_id=run_id, session_ref=session_ref)
        return _ok(task_id=tid, comment_id=cid)


def _store_attachment(board, tid, filename, data, content_type, **extra: Any) -> str:
    """Store via ``kanban_db.store_attachment_bytes`` (shared size cap, per-task
    dir, metadata row) so agent, dashboard, and CLI surfaces stay in lockstep."""
    with _board(board, verb="attach", card_ids=(tid,)) as (kb, conn):
        store = kb.SqliteRecordStore(conn)
        att_id = store.store_attachment_bytes(
            tid, str(filename), data,
            content_type=content_type, uploaded_by="agent", board=board)
        return _ok(task_id=tid, attachment_id=att_id, size=len(data), **extra)


def _read_attach_source_path(raw: str, max_bytes: int) -> bytes:
    """Read a ``kanban_attach`` source file from the host filesystem: absolute path
    (after ``~`` expansion) to a regular file, so the result never depends on the
    process cwd. Reads at most ``max_bytes + 1`` bytes: an oversize file is then
    rejected by ``store_attachment_bytes``'s own cap without being buffered whole."""
    # Never strip: ``/tmp/report `` and ``/tmp/report`` are different files,
    # and stripping would attach the second while reporting success (C6).
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        raise ValueError(f"path must be absolute: {raw!r}")
    if not os.path.isfile(expanded):
        raise ValueError(f"not a regular file: {expanded}")
    with open(expanded, "rb") as fh:
        return fh.read(max_bytes + 1)


def _read_attach_backend_path(raw: str, max_bytes: int, task_id: str) -> bytes:
    """Read a ``kanban_attach`` source file where the agent's terminal runs (ssh pool host,
    container), through the environment ``read_file`` uses. The agent host is never read: the
    same path there may be a different file."""
    import tempfile
    from pathlib import Path
    from tools.builtin.files.tool import _get_file_ops

    ops = _get_file_ops(task_id)
    expanded = ops._expand_path(raw)
    if not expanded.startswith("/"):
        raise ValueError(f"path must be absolute: {raw!r}")
    with tempfile.TemporaryDirectory(prefix="hermes-attach-") as tmp:
        dest = Path(tmp) / "file"
        ops.env.fetch_file(expanded, dest, max_bytes=max_bytes)
        return dest.read_bytes()


@_kanban_handler("kanban_attach")
def _handle_attach(args: dict, **kw) -> str:
    """Attach a file to a task, read byte-exact from ``path`` or decoded from base64."""
    from hermes_cli import kanban_db as kb
    tid = _worker_guard("kanban_attach", args)
    source_path = args.get("path")
    content_b64 = args.get("content_base64")
    has_path = isinstance(source_path, str) and bool(source_path.strip())
    has_b64 = content_b64 is not None and bool(str(content_b64).strip())
    _check(has_path != has_b64,
           "pass exactly one of path (preferred: the file is read server-side, "
           "byte-exact) or content_base64")
    import hashlib
    expected = args.get("expected_sha256")
    # A supplied digest the caller meant to verify against must never be
    # silently discarded into an unverified store (C7 k138).
    _check(expected is None or (isinstance(expected, str) and expected.strip()),
           "expected_sha256 must be a non-empty hex SHA-256 string when supplied "
           "(omit it to attach a path unverified); nothing stored")
    if has_path:
        # The bytes never pass through the model: a model re-emitting a file as
        # base64 transcribes it token by token and drops or invents characters on
        # larger payloads (t_31148bf8).
        backend = "local"
        try:
            # The terminal's own resolver: per-turn profile scope, config.yaml bridge, kanban
            # placement. It raises when the profile's policy refuses a terminal.
            from tools.terminal_tool import _get_env_config
            backend = _get_env_config()["env_type"]
            if backend == "local":
                data = _read_attach_source_path(source_path, kb.KANBAN_ATTACHMENT_MAX_BYTES)
            else:
                data = _read_attach_backend_path(
                    source_path, kb.KANBAN_ATTACHMENT_MAX_BYTES, kw.get("task_id") or "default")
        except Exception as e:  # a backend that cannot start raises its own types
            where = "" if backend == "local" else f" on the {backend!r} terminal backend"
            raise _Reject(f"kanban_attach: cannot read path{where}: {e}; nothing stored")
        filename = args.get("filename") or os.path.basename(os.path.expanduser(source_path))
    else:
        filename = args.get("filename")
        import base64
        import binascii
        try:
            data = base64.b64decode(str(content_b64), validate=True)
        except (binascii.Error, ValueError) as e:
            raise _Reject(f"content_base64 is not valid base64: {e}")
        _check(expected is not None,
               "expected_sha256 is required with content_base64 (or pass path instead, "
               "which reads the file byte-exact)")
    _check(filename and str(filename).strip(), "filename is required")
    digest = hashlib.sha256(data).hexdigest()
    _check(expected is None or expected.strip().lower() == digest,
           "expected_sha256 does not match the attachment bytes; nothing stored")
    return _store_attachment(
        args.get("board"), tid, filename, data, args.get("content_type"), sha256=digest)


_MAX_ATTACH_URL_REDIRECTS = 5


def _download_url_with_cap(url: str, max_bytes: int) -> tuple[bytes, Optional[str]]:
    """Fetch ``url`` over http(s) capped at ``max_bytes`` -> ``(data, content_type)``.
    Every hop is SSRF-checked (redirects followed manually) so a model-controlled URL, or a
    public host 302ing, cannot reach loopback/private/cloud-metadata ranges. ``ValueError``
    for bad scheme, blocked target, too many redirects, or a body over the cap (checked
    while streaming, so nothing oversize is buffered)."""
    from urllib.parse import urljoin, urlparse
    import httpx
    from utils.url_safety import is_safe_url
    current_url = url
    for _ in range(_MAX_ATTACH_URL_REDIRECTS + 1):
        scheme = (urlparse(current_url).scheme or "").lower()
        if scheme not in ("http", "https"):
            raise ValueError(f"unsupported URL scheme {scheme!r}; only http/https are allowed")
        if not is_safe_url(current_url):
            raise ValueError(
                f"URL blocked by SSRF protection (private/internal address): {current_url}")
        chunks: list[bytes] = []
        total = 0
        with httpx.stream("GET", current_url, headers={"User-Agent": "hermes-kanban/attach"},
                          timeout=30, follow_redirects=False) as resp:
            if resp.is_redirect:
                location = resp.headers.get("location")
                if not location:
                    raise ValueError(f"redirect without Location header from {current_url}")
                current_url = urljoin(current_url, location)
                continue
            resp.raise_for_status()
            content_type = (resp.headers.get("content-type") or "").split(";")[0].strip() or None
            for chunk in resp.iter_bytes(1024 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"attachment exceeds {max_bytes // (1024 * 1024)} MB limit")
                chunks.append(chunk)
        return b"".join(chunks), content_type
    raise ValueError(f"too many redirects fetching {url}")


@_kanban_handler("kanban_attach_url")
def _handle_attach_url(args: dict, **kw) -> str:
    """Attach a file fetched server-side from an http(s) URL (shared size cap)."""
    from hermes_cli import kanban_db as kb
    tid = _worker_guard("kanban_attach_url", args)
    url = str(_require_text(args, "url")).strip()
    filename = args.get("filename") or args.get("title")
    if not filename or not str(filename).strip():
        # Derive a name from the URL path's leaf component.
        from urllib.parse import unquote, urlparse
        filename = unquote(urlparse(url).path.rsplit("/", 1)[-1]).strip() or "download"
    try:
        data, fetched_ct = _download_url_with_cap(url, kb.KANBAN_ATTACHMENT_MAX_BYTES)
    except ValueError as e:
        return tool_error(f"kanban_attach_url: {e}")
    except Exception as e:
        logger.exception("kanban_attach_url download failed")
        return tool_error(f"kanban_attach_url: failed to fetch {url}: {e}")
    return _store_attachment(
        args.get("board"), tid, filename, data, args.get("content_type") or fetched_ct)


@_kanban_handler("kanban_attachments")
def _handle_attachments(args: dict, **kw) -> str:
    """List a task's attachments (read-only; no ownership restriction)."""
    tid = _require_task_id(args)
    with _board(args.get("board"), verb="attachments", card_ids=(tid,)) as (kb, conn):
        store = kb.SqliteRecordStore(conn)
        _existing_task(kb, conn, tid)
        return json.dumps({
            "ok": True, "task_id": tid,
            "attachments": [
                _fields(a, _ATTACHMENT_FIELDS) for a in store.list_attachments(tid)]})


# One read returns at most this many bytes. Base64 of 64 KiB is ~87K chars, under the
# 100K-char default tool-result budget, so the reply is never spilled to a host file
# a pool-host worker cannot open (t_0fc58360).
KANBAN_ATTACHMENT_READ_MAX_BYTES = 64 * 1024


def _readable_task_ids(kb, conn, own_tid: str) -> set[str]:
    """Cards a dispatcher-owned worker may read attachment bytes from: its own card
    and its direct parents (handoff files)."""
    store = kb.SqliteRecordStore(conn)
    return {own_tid, *store.parent_ids(own_tid)}


@_kanban_handler("kanban_attachment_read")
def _handle_attachment_read(args: dict, **kw) -> str:
    """Return one attachment's bytes through the board connection, so a worker whose
    terminal runs on a pool host can read what it cannot reach by ``stored_path``.
    The file is located from the DB row only; no caller path is ever opened."""
    import base64
    import hashlib
    raw_id = args.get("attachment_id")
    try:
        att_id = int(raw_id)
    except (TypeError, ValueError):
        raise _Reject("attachment_id is required (an integer from kanban_attachments)")
    encoding = str(args.get("encoding") or "auto").strip().lower()
    _check(encoding in ("auto", "base64"), "encoding must be 'auto' or 'base64'")
    cap = KANBAN_ATTACHMENT_READ_MAX_BYTES
    ranged = args.get("offset") is not None or args.get("length") is not None
    try:
        offset = int(args.get("offset") or 0)
        length = int(args["length"]) if args.get("length") is not None else cap
    except (TypeError, ValueError):
        raise _Reject("offset and length must be integers (bytes)")
    _check(offset >= 0, "offset must be >= 0")
    _check(1 <= length <= cap, f"length must be between 1 and {cap} bytes")
    tid = _require_task_id(args)
    owned = _owned_worker_task_id()
    with _board(args.get("board"), verb="attachment_read", card_ids=(tid,)) as (kb, conn):
        store = kb.SqliteRecordStore(conn)
        _existing_task(kb, conn, tid)
        if owned:
            allowed = _readable_task_ids(kb, conn, owned)
            _check(tid in allowed,
                   f"kanban_attachment_read refused: a worker on {owned} may read attachments of its "
                   f"own card and its parents ({', '.join(sorted(allowed))}), not {tid}")
        att = store.get_attachment(att_id)
        _check(att is not None and att.task_id == tid,
               f"attachment {att_id} is not an attachment of {tid}")
        # The row's path must resolve inside the card's own attachments dir.
        base = kb.task_attachments_dir(tid).resolve()
        try:
            path = Path(att.stored_path).resolve(strict=True)
        except (OSError, RuntimeError):
            raise _Reject(f"attachment {att_id} of {tid}: stored file is missing on the board host")
        _check(path.is_relative_to(base) and path.is_file(),
               f"attachment {att_id} of {tid}: stored file is not inside the card's attachments "
               "directory; refusing to read it")
    # One pass: hash the whole file, keep only the requested range.
    whole = hashlib.sha256()
    data = b""
    size = 0
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            lo, hi = max(offset - size, 0), min(offset + length - size, len(block))
            if lo < hi:
                data += block[lo:hi]
            whole.update(block)
            size += len(block)
    _check(ranged or size <= cap,
           f"attachment {att_id} ({att.filename}) is {size} bytes, over the "
           f"{cap}-byte kanban_attachment_read cap; nothing returned. Read it in ranges "
           f"with offset/length (each at most {cap} bytes)")
    _check(offset <= size, f"offset {offset} is past the end of attachment {att_id} ({size} bytes)")
    out: dict[str, Any] = {
        "task_id": tid, "attachment_id": att_id, "filename": att.filename,
        "content_type": att.content_type, "size_bytes": size,
        "sha256": whole.hexdigest(), "offset": offset, "size": len(data),
        "eof": offset + len(data) >= size}
    if ranged:
        out["range_sha256"] = hashlib.sha256(data).hexdigest()
    b64 = {"encoding": "base64", "content_base64": base64.b64encode(data).decode("ascii")}
    if encoding == "auto":
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is not None:
            reply = _ok(**out, encoding="utf-8", text=text)
            # JSON escaping can inflate text up to 6x (NUL -> \u0000); an over-budget
            # result is spilled to a board-host file a pool worker cannot open.
            from tools.results import DEFAULT_RESULT_SIZE_CHARS
            if len(reply) <= DEFAULT_RESULT_SIZE_CHARS:
                return reply
            b64["note"] = (f"UTF-8 text serialized to {len(reply)} chars (JSON escaping), over "
                           f"the {DEFAULT_RESULT_SIZE_CHARS}-char tool-result budget; "
                           "returned as base64")
    return _ok(**out, **b64)


def _persisted_session_id(session_id: Optional[str]) -> Optional[str]:
    """Return a session id only when it is present in this profile's state.db."""
    if not session_id:
        return None
    with ExitStack() as handles:
        try:
            from hermes_constants import get_hermes_home
            from persistence_assembly import open_persistence_reader

            state = handles.enter_context(open_persistence_reader(get_hermes_home()))
            state.ready()
        except Exception:  # state.db may not exist for a CLI/dashboard invocation
            logger.debug("Could not open state.db to verify Kanban provenance", exc_info=True)
            return None
        return session_id if state.sessions.get(session_id) else None


def _slot_note(requested, stored) -> Optional[str]:
    """``stored as slot X, currently id Y`` when the board kept the slot for the id asked for."""
    from hermes_cli.model_registry import slot_store_note

    return slot_store_note(requested, stored, keep="kanban_create field force_model=<reason>")


@_kanban_handler("kanban_create")
def _handle_create(args: dict, **kw) -> str:
    """Create a (child) task; orchestrator workers use this to fan out."""
    _reject_delegated_child_mutation("kanban_create")
    title = _require_text(args, "title")
    assignee = args.get("assignee")
    _check(assignee, "assignee is required — name the profile that should execute this "
                     "task (the dispatcher will only spawn tasks with an assignee)")
    # Workspace sharing is always explicit: omitted fields mean a fresh scratch workspace
    # even for a dispatcher-spawned creator (reusing the parent's path would let a child
    # mutate review evidence or race its checkout). Project identity is the one safe thing
    # to inherit implicitly (the DB turns it into a fresh per-task worktree).
    workspace_kind, workspace_path = args.get("workspace_kind"), args.get("workspace_path")
    # See #67567. ``project=""`` is an explicit "no project" (no ``or`` collapse, #106342).
    project_id = args["project"] if "project" in args else args.get("project_id")
    project_source_task_id = None
    triage, skills, goal_mode = (
        _parse_bool_arg(args, "triage"), _coerce_str_list(args.get("skills"), "skills", "skill names"),
        _parse_bool_arg(args, "goal_mode"))
    # D-O1 (t_6281f908): a worker/cron/gateway create that resolves no home
    # is refused unless ``unhomed`` is passed.
    unhomed = _parse_bool_arg(args, "unhomed")
    # Fork arg name ``model_override`` is the surviving contract (tests + schema);
    # upstream's ``model`` alias is also accepted.
    model_override = args.get("model_override")
    if model_override is None:
        model_override = args.get("model")
    _check(model_override is None or isinstance(model_override, str),
           f"model_override must be a model name string, got {type(model_override).__name__}")
    provider_override = args.get("provider")
    _check(model_override or not provider_override, "'provider' requires 'model' to be set as well")
    reasoning_effort = args.get("reasoning_effort")
    parents = _coerce_str_list(args.get("parents") or [], "parents", "task ids")
    parents_kind = args.get("parents_kind")
    force_reason = args.get("force_reason")
    _check(force_reason is None or isinstance(force_reason, str), "force_reason must be a string")
    not_a_duplicate = args.get("not_a_duplicate")
    _check(not_a_duplicate is None or isinstance(not_a_duplicate, str),
           "not_a_duplicate must be a reason string")
    force_reason = force_reason or not_a_duplicate
    i_mean_blocks = _parse_bool_arg(args, "i_mean_blocks")
    until_raw = args.get("until")
    force_model = args.get("force_model")
    _check(force_model is None or isinstance(force_model, str), "force_model must be a reason string")
    model_rewritten = None  # G7 (t_1e1450d1): a RETIRED id becomes its successor unless forced
    if model_override and not (force_model or "").strip():
        from hermes_cli.model_registry import retired_resolve
        model_override, note, refusal = retired_resolve(model_override)
        model_rewritten = note or refusal
    allow_flagship = args.get("allow_flagship")
    _check(allow_flagship is None or isinstance(allow_flagship, str),
           "allow_flagship must be a reason string")
    # The board's create code sees every caller's REAL body; the hook sees one agent's call (t_4743853f).
    body = args.get("body")
    body = body if isinstance(body, str) else None
    from hermes_cli import kanban_requires_words as _krw
    from hermes_cli import kanban_studio_browser_pin as _ksbp
    from hermes_cli import kanban_retired_repo as _krr
    for why in (_krw.refusal(body), _ksbp.refusal(body), _krr.refusal(body)):
        _check(not why, f"kanban_create: {why}")
    from hermes_cli import kanban_worker_policy as _worker_policy
    # allow_flagship authority (operator label, not a dispatched worker) is
    # judged by create_task itself, before any write.
    with _board(args.get("board"), verb="create",
                card_ids=(*parents, args.get("continues"), args.get("workspace_of"))) as (kb, conn):
        store = kb.SqliteRecordStore(conn)
        until = None
        if until_raw not in (None, ""):
            try:
                until = kb.parse_wake_at(str(until_raw))
            except ValueError:
                raise _Reject(f"invalid until {until_raw!r} (+<N>[smhd], epoch seconds or ISO-8601)")
        from gateway.session_context import get_session_env
        from agent.subagents.background import _current_origin_session_id
        self_tid = (os.environ.get("HERMES_KANBAN_TASK")
                    if _is_dispatcher_owned_worker() else None)
        self_task = store.get_task(self_tid) if self_tid else None
        # The worker/API runtime may be transient; the owning task's origin is durable.
        # The ambient id is the request-scoped ContextVar binding, not the process-global
        # os.environ: in a multi-session gateway the env holds the LAST agent built, and an
        # id that never reached its ``sessions`` row is provenance pointing at nothing.
        # Then the fork's gateway-aware contextvar resolver, then the raw env.
        session_id = (_persisted_session_id(args.get("session_id"))
                      or (self_task.session_id if self_task else None)
                      or _persisted_session_id(_current_origin_session_id())
                      or _persisted_session_id(_current_session_id())
                      or _persisted_session_id(get_session_env("HERMES_SESSION_ID", "")))
        if project_id is None and not args.get("workspace_of") and self_task is not None and self_task.project_id:
            # A worker's own projects.db is per-profile while the board is shared, so
            # the parent card is handed over as the source the DB can re-check. The
            # explicit workspace counts as the parent's only when both are the same
            # ``dir``; a child pointed anywhere else must not acquire the project.
            if (workspace_kind is None and workspace_path is None) or same_dir_workspace(
                    workspace_kind, workspace_path, self_task.workspace_kind, self_task.workspace_path):
                project_id, project_source_task_id = self_task.project_id, self_task.id
        # Prism a8e263caef71: "false" is a truthy string; normalise before the default helper.
        boomerang_arg = (None if args.get("boomerang_wake") is None
                         else _parse_bool_arg(args, "boomerang_wake"))
        boomerang = _auto_boomerang(
            boomerang_arg,
            worker=_is_dispatcher_owned_worker(),
            subscribed=bool(not unhomed and _auto_wake(args.get("wake"))
                            and _resolve_notify_target()
                            and cfg_get(load_config(), "kanban", "auto_subscribe_on_create", default=True))
            # Ace 2026-11-06: an explicit home with a routable chat is subscribed too,
            # whatever the caller's env (script/cron creates carry no gateway identity).
            or bool(not unhomed and args.get("session_id") and session_id
                    and routable_home_target(session_id) is not None))
        try:
            new_tid = store.create_task(
                title=_redact(str(title).strip()), body=_redact_opt(args.get("body")), assignee=str(assignee),
                parents=tuple(parents), parents_kind=parents_kind, continues=args.get("continues"),
                workspace_of=args.get("workspace_of") or None,
                tenant=args.get("tenant") or os.environ.get("HERMES_TENANT"),
                priority=(_opt_int(args.get("priority")) if args.get("priority") is not None
                          else _tool_default_priority(conn)),
                workspace_kind=workspace_kind, workspace_path=workspace_path, project_id=project_id,
                # Board-project inheritance must read the board this call opened, not the
                # session's current board.
                board=args.get("board"),
                project_source_task_id=project_source_task_id, triage=triage,
                creator_task_id=self_tid,
                idempotency_key=args.get("idempotency_key"),
                max_runtime_seconds=_opt_int(args.get("max_runtime_seconds")), skills=skills,
                model_override=model_override, provider_override=provider_override,
                force_model_reason=force_model, keep_literal_model=bool(model_rewritten),
                flagship_override_reason=allow_flagship,
                flagship_override_author=_persisted_identity(),
                reasoning_effort=reasoning_effort,
                goal_mode=goal_mode, goal_max_turns=_opt_int(args.get("goal_max_turns")),
                completion_contract=args.get("completion_contract"),
                # Only the caller's own choice; create_task applies the default and records which.
                boomerang_wake=boomerang_arg,
                initial_status=str(args.get("initial_status") or "running"),
                # Fan-out brake: worker-created cards park per kanban.worker_created_status.
                forced_status=_worker_policy.resolve_park_status(
                    initial_status=str(args.get("initial_status") or "running"), triage=bool(triage)),
                created_by=_persisted_identity(), session_id=None if unhomed else session_id,
                session_explicit=unhomed, require_home=True,
                # Named only if it SURVIVED resolution: a discarded raw session_id fell back
                # to the caller above (Prism e4bda5926881).
                home_named=bool(_persisted_session_id(args.get("session_id"))),
                duplicate_guard=True, force_reason=force_reason,
                until=until, time_gate_guard=True, i_mean_blocks=i_mean_blocks)
        except kb.OrchestratorHomeRequired as exc:
            # t_043d310e: name the tool's parameter, and say plainly when the named
            # home is a session this profile cannot see (another profile's).
            raw = str(args.get("session_id") or "").strip()
            if raw and not _persisted_session_id(raw):
                raise _Reject(f"kanban_create: home {raw} is not a session of this profile: "
                              f"create it from the CLI with --session {raw}") from exc
            raise ValueError(str(exc).replace("--session ", "session_id=")) from exc
        dup_warning = store.near_duplicate_warning(new_tid)
        scope_warning = kb.inferred_scope_warning(store.get_task(new_tid).body)
        # Placeholder-assignee lint (``default``/``apollo``/``human:x``) runs inside
        # ``create_task`` so it can see the parent's lane (r16 K); read the remap back.
        _remap_row = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND "
            "kind = 'assignee_remapped' ORDER BY id DESC LIMIT 1", (new_tid,)).fetchone()
        assignee_remap = json.loads(_remap_row[0]) if _remap_row and _remap_row[0] else None
        landed = _fields(store.get_task(new_tid),
                         _CREATED_FIELDS + ("reasoning_effort", "boomerang_wake"))
        wait = [e for e in store.list_events(new_tid) if e.kind == "dependency_wait"]
        gate = {"gated": True, "gated_by": wait[-1].payload["parent"]} if wait else {"gated": False}
        subscribed = _maybe_auto_subscribe(
            conn, new_tid,
            # boomerang wake is a wake level: it always subscribes as a waker.
            wake=(True if boomerang
                  else args.get("wake") if isinstance(args.get("wake"), bool) else None),
            # t_ea40ff83: an explicit foreign home subscribes the home, not this chat.
            # Prism 8efbb3c7ece2: the PERSISTED home (an idempotency hit or an
            # inherited home can differ from the session_id argument).
            explicit_home=((store.get_task(new_tid).session_id or "",
                            _current_session_id()
                            or get_session_env("HERMES_SESSION_ID", "") or None)
                           if args.get("session_id") and session_id else None),
            # Ace 2026-11-06: the env-less home row is the boomerang default's
            # half; an opt-out (or worker) create keeps today's no-row behaviour.
            home_fallback=bool(boomerang) and not _is_dispatcher_owned_worker())
        from hermes_cli.kanban_boomerang_default import wake_route
        from hermes_cli.kanban_create_placement import preview_line
        placement = preview_line(conn, new_tid)  # t_0a5740f3: where it will run, which line decided it
        from hermes_cli.kanban_requires_inherit import not_inherited_note
        not_inherited = not_inherited_note(conn, new_tid)  # t_41763e36: the caller sees it here
        # ``wake_route``: whether any chat will actually be woken (never assumed).
        return _ok(task_id=new_tid, **landed, **gate, subscribed=subscribed,
                   wake_route=wake_route(conn, new_tid),
                   **({"placement": placement} if placement else {}),
                   **({"requires_not_inherited": not_inherited} if not_inherited else {}),
                   **({"assignee_remapped": assignee_remap} if assignee_remap else {}),
                   **({"model_rewritten": model_rewritten}
                      if model_rewritten and store.get_task(new_tid).model_override
                      in (model_override, model_override.partition("/")[2]) else {}),
                   **({"model_canonicalised": _canon} if (_canon := _slot_note(
                       model_override, store.get_task(new_tid).model_override)) else {}),
                   **({"near_duplicates": dup_warning.get("duplicates", [])} if dup_warning else {}),
                   **brief_warnings(landed["workspace_kind"], title, args.get("body"),
                                    (assignee_remap or {}).get("to", assignee), skills),
                   **({"scope_warning": scope_warning} if scope_warning else {}))


def _live_tui_session_key(session_key: str, profile: Optional[str]) -> str:
    """Re-resolve a TUI session key at subscribe time: the inherited ``HERMES_SESSION_KEY``
    can name a session already superseded by a compaction fork, and a subscription bound to
    the dead key silently drops every later completion notification (#110068). Maps the key
    to its continuation tip via the session store's lineage walk. Best-effort, fail-open:
    any error (or an unresolvable key) returns *session_key* unchanged."""
    home = None
    if profile and profile != "default":
        try:
            from pathlib import Path
            from hermes_cli.profiles import get_profile_dir, profile_exists
            if profile_exists(profile):
                home = Path(get_profile_dir(profile))
        except Exception:
            home = None
    try:
        from persistence_assembly import open_persistence, profile_scope
        persistence = open_persistence(profile_scope(home=home))
        try:
            return persistence.lineage.resolve_resume_target(session_key) or session_key
        finally:
            persistence.close()
    except Exception:
        return session_key


def _resolve_notify_target(*, require_platform_identity: bool = False,
                           wake: Optional[bool] = None) -> Optional[dict[str, Any]]:
    """``kanban_db.add_notify_sub`` kwargs for the calling session, or None (CLI/cron/tests).
    Gateway sessions: ``HERMES_SESSION_PLATFORM``/``CHAT_ID`` ContextVars. TUI/desktop:
    those are cleared but the subprocess inherits ``HERMES_SESSION_KEY`` -> ``platform="tui"``
    for the TUI poller. ``HERMES_SESSION_ID`` is deliberately NOT a fallback: it is set for
    every CLI/ACP invocation and would auto-subscribe every CLI run.

    ``require_platform_identity=True`` (the CLI create path) accepts only a full gateway
    identity and skips the TUI fallback: a bare CLI/cron/script create has no delivery
    channel and must stay silent (#19718).

    Delivery mode for a gateway session (Ace 2026-10-03 13:28, t_74bf5296): ``wake=None``
    follows ``kanban.auto_subscribe_wake`` (default True, so ``'notify+wake'``);
    ``wake=False`` is notify-only; ``wake=True`` forces wake. The store grants the wake only
    to ONE chat per card (``kanban_db_notify._claim_wake``); a second subscriber is stored
    ``notify``. Under measured host contention the notifier downgrades a wake to a notify
    per EVENT (``kanban_wake_gate``); the subscription is not changed."""
    from gateway.session_context import get_session_env as env
    platform, chat_id = env("HERMES_SESSION_PLATFORM", ""), env("HERMES_SESSION_CHAT_ID", "")
    if not platform or not chat_id:
        session_key = env("HERMES_SESSION_KEY", "") or os.environ.get("HERMES_SESSION_KEY", "")
        if require_platform_identity or not session_key:
            return None
        platform, chat_id = "tui", session_key
    return resolve_notify_target_for_source({
        "platform": platform, "chat_id": chat_id,
        "chat_type": env("HERMES_SESSION_CHAT_TYPE", ""),
        "thread_id": env("HERMES_SESSION_THREAD_ID", ""),
        "user_id": env("HERMES_SESSION_USER_ID", ""),
        "user_id_alt": env("HERMES_SESSION_USER_ID_ALT", ""),
        "scope_id": env("HERMES_SESSION_SCOPE_ID", ""),
        "parent_chat_id": env("HERMES_SESSION_PARENT_CHAT_ID", ""),
        "message_id": env("HERMES_SESSION_MESSAGE_ID", ""),
        "profile": env("HERMES_SESSION_PROFILE", ""),
    }, wake=wake, session_id=env("HERMES_SESSION_ID", ""))


def resolve_notify_target_for_source(source: dict[str, Any], *,
                                     wake: Optional[bool] = None,
                                     session_id: Optional[str] = None) -> dict[str, Any]:
    """``add_notify_sub`` kwargs for a session identified by its ``SessionSource`` dict
    (``SessionSource.to_dict()`` shape: the persisted ``sessions.origin_json``, or the
    calling turn's bound vars). The ONE resolver: the calling session and a foreign home
    (t_ea40ff83, operator ruling 14:0x) both go through it, so a home's sub is exactly
    what the home session itself would write. Pure apart from config/profile/state.db reads.

    ``notifier_profile`` with no ``profile`` in the source: the profile whose state.db holds
    ``session_id`` (t_e861b07c), else the process's profile. An aegis turn ran
    ``hermes -p default kanban create --session <its own sid>``: the process profile read
    "default", the default gateway claimed the card's wakes and could never deliver them."""
    def _s(key: str) -> str:
        value = source.get(key)
        return "" if value is None else str(value)

    platform, chat_id = _s("platform"), _s("chat_id")
    chat_type = _s("chat_type") or None
    if chat_type:
        # Canonicalize on WRITE, not only on read: a Discord guild chat is keyed
        # 'group' by build_session_key; persisting the raw envelope spelling
        # ('channel') writes a row that cannot match its own chat's routing entry,
        # so the wake keys an identity-less session and mints a phantom (#682 fixed
        # the readers; this is the writer). canonical_chat_type is a no-op for
        # non-Discord platforms.
        try:
            from gateway.routing_identity import canonical_chat_type
            chat_type = canonical_chat_type(platform, chat_type)
        except Exception:  # never block a subscription
            pass
    thread_id = _s("thread_id") or None
    message_id = _s("message_id")
    notifier_profile = _s("profile")
    if not notifier_profile and session_id:
        from hermes_cli.kanban_db import session_owner_profile
        notifier_profile = session_owner_profile(session_id) or ""
    if not notifier_profile:
        from hermes_cli.profiles import current_profile_name
        notifier_profile = current_profile_name("default")
    if platform == "tui":
        # The inherited key can be stale after a compaction fork (#110068): bind the
        # subscription to the live continuation tip, not the key the process started with.
        chat_id = _live_tui_session_key(chat_id, notifier_profile)
    delivery_metadata: dict[str, Any] = {
        k: v for k, v in (
            ("thread_id", thread_id), ("chat_type", chat_type),
            ("scope_id", _s("scope_id") or _s("guild_id")),
            ("parent_chat_id", _s("parent_chat_id")),
        ) if v}
    if (platform.lower() == "telegram" and thread_id
            and (chat_type or "").lower() in {"dm", "direct", "private"}):
        delivery_metadata["telegram_dm_topic_reply_fallback"] = True
        if str(thread_id) not in {"", "1"}:
            delivery_metadata["direct_messages_topic_id"] = str(thread_id)
        if message_id:
            delivery_metadata["telegram_reply_to_message_id"] = str(message_id)
    return dict(
        platform=platform, chat_id=chat_id, chat_type=chat_type, thread_id=thread_id,
        user_id=_s("user_id") or None,
        user_id_alt=_s("user_id_alt") or None,
        notifier_profile=notifier_profile,
        # None -> add_notify_sub's platform default: 'notify' everywhere except
        # api_server, whose only delivery mechanism is the wake self-post.
        delivery_mode="notify+wake" if (_auto_wake(wake) and platform != "tui") else None,
        delivery_metadata=delivery_metadata or None)


def _auto_boomerang(value: Optional[bool], *, worker: bool, subscribed: bool) -> Optional[bool]:
    """Whether this create SUBSCRIBES its chat as a boomerang waker. Only operator-created
    auto-subscriptions follow the runtime default here; the card's own ``boomerang_wake``
    default is applied for every producer by ``kanban_db.create_task``."""
    if value is not None:
        return bool(value)
    if worker or not subscribed:
        return None
    return cfg_get(load_config(), "kanban", "auto_subscribe_boomerang", default=True) is True


def _auto_wake(wake: Optional[bool]) -> bool:
    """``wake=None`` -> ``kanban.auto_subscribe_wake`` (default True, t_74bf5296)."""
    if wake is not None:
        return bool(wake)
    try:
        return bool(cfg_get(load_config(), "kanban", "auto_subscribe_wake", default=True))
    except Exception:
        return True


def _maybe_auto_subscribe(conn: Any, task_id: str, *, wake: Optional[bool] = None,
                          explicit_home: Optional[tuple[str, Optional[str]]] = None,
                          home_fallback: bool = False) -> bool:
    """Subscribe the calling session to completion/block events; True iff a row was
    written (surfaced as ``subscribed`` so an orchestrator can fall back to explicit
    ``kanban_notify-subscribe``). Gated by ``kanban.auto_subscribe_on_create`` (default
    True); an explicit ``wake=True`` (boomerang wake implies it) is a request, not
    bookkeeping, and bypasses that gate (Prism 2ddacd377db2). Failures are logged and
    swallowed: bookkeeping must never fail kanban_create."""
    if wake is not True:
        try:
            if not cfg_get(load_config(), "kanban", "auto_subscribe_on_create", default=True):
                return False
        except Exception:
            pass  # unreadable config keeps the user-friendly default (True)
    return subscribe_calling_session(conn, task_id, wake=wake, explicit_home=explicit_home,
                                     home_fallback=home_fallback)


def routable_home_target(home_sid: Optional[str], *,
                         wake: Optional[bool] = None) -> Optional[dict[str, Any]]:
    """The notify sub for an explicit home session's own chat, or None.

    Ace 2026-11-06 ("make it the default and automatic"): a create that names its home
    (``--session <sid>`` / ``session_id``) and whose home resolves to a routable origin
    chat defaults to boomerang wake and subscribes that chat, even when the caller's env
    carries no gateway identity (scripts, cron, execute_code). Operator pseudo-homes,
    unknown sessions, CLI/TUI/API origins and an unreadable state.db all return None:
    the create then behaves exactly as before (no level, no row)."""
    from hermes_cli import kanban_db as _kb
    from gateway import kanban_home_route as _hr

    home_sid = (home_sid or "").strip()
    if not home_sid or _kb.is_operator_home(home_sid):
        return None
    try:
        row = _hr.read_session_row(home_sid)
    except _hr.SessionLookupError as exc:
        logger.warning("kanban: home %s unreadable (%s); no home default", home_sid, exc)
        return None
    if _hr.home_from_row(home_sid, row).target is None:
        return None
    return resolve_notify_target_for_source(json.loads(row["origin_json"]), wake=wake,
                                            session_id=home_sid)


def _home_target(task_id: str, home_sid: str, caller_sid: Optional[str],
                 target: dict[str, Any], *, wake: Optional[bool] = None) -> Optional[dict[str, Any]]:
    """The sub to write when a create names an explicit home (t_ea40ff83).

    A cron job run from one chat (a detached-run queued in #github-alternatives)
    minted main-red cards with ``--session <the SLA lane's #apollo session>``, and
    the create subscribed the CALLING chat: every handoff of those foreign cards
    reached a session that must not act on them, and the home heard nothing.
    Rule: a home outside the caller's lineage subscribes what the HOME session itself
    would subscribe: :func:`resolve_notify_target_for_source` over its persisted
    origin, with the requested ``wake``. Nothing is copied from the caller's target
    (operator ruling 14:0x; Prism 227e930fa156, ef5ec124c1bf). An operator pseudo-home
    keeps the caller (any operator session may act on it). A real home with no routable
    chat (unknown session, CLI origin) or an unreadable state.db subscribes nobody: the
    lifecycle/owner-wake fallback owns it, and a misroute is worse than #logs."""
    from hermes_cli import kanban_db as _kb
    from gateway import kanban_home_route as _hr

    home_sid = (home_sid or "").strip()
    if (not home_sid or _kb.is_operator_home(home_sid)
            or (caller_sid and home_sid in _kb.home_ids(caller_sid))):
        return target
    try:
        row = _hr.read_session_row(home_sid)
    except _hr.SessionLookupError as exc:
        logger.warning("kanban: %s home %s unreadable (%s); not subscribing caller chat %s",
                       task_id, home_sid, exc, target["chat_id"])
        return None
    home = _hr.home_from_row(home_sid, row)
    if home.target is None:
        logger.info("kanban: %s homed to %s (%s); caller chat %s not subscribed",
                    task_id, home_sid, home.reason, target["chat_id"])
        return None
    # home_from_row already proved origin_json parses to a routable dict.
    origin = json.loads(row["origin_json"])
    logger.info("kanban: %s homed to %s; subscribing home %s (caller chat %s)",
                task_id, home_sid, home.target.chat_id, target["chat_id"])
    return resolve_notify_target_for_source(origin, wake=wake, session_id=home_sid)


def _redirect_excluded_chat(task_id: str, target: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Apply ``kanban.auto_subscribe_redirect_chats`` ({chat_id: chat_id or ""}) to an
    AUTO subscription. A listed chat (a project/alert channel) is never auto-subscribed:
    the sub moves to the mapped chat on the same platform, or is dropped when the value is
    empty. The tool and CLI create paths, including the boomerang home fallback, pass
    through here before attempting to add a new row. Existing rows keep admission priority."""
    try:
        redirects = cfg_get(load_config(), "kanban", "auto_subscribe_redirect_chats", default={})
    except Exception:
        return target
    redirects = {str(k): v for k, v in redirects.items()} if isinstance(redirects, dict) else {}
    if str(target["chat_id"]) not in redirects:
        return target
    dest = str(redirects[str(target["chat_id"])] or "").strip()
    if not dest:
        logger.info("kanban: %s auto-sub to excluded chat %s dropped", task_id, target["chat_id"])
        return None
    logger.info("kanban: %s auto-sub %s -> %s (auto_subscribe_redirect_chats)",
                task_id, target["chat_id"], dest)
    # Reply anchors, thread IDs and a parent chat ID belong to the old chat.
    meta = {k: v for k, v in (target.get("delivery_metadata") or {}).items()
            if k in {"chat_type", "scope_id"}}
    return dict(target, chat_id=dest, thread_id=None, delivery_metadata=meta or None)


def subscribe_calling_session(
    conn: Any, task_id: str, *, require_platform_identity: bool = False,
    wake: Optional[bool] = None, takeover: bool = False,
    explicit_home: Optional[tuple[str, Optional[str]]] = None,
    home_fallback: bool = False,
) -> bool:
    """Resolve the calling session's delivery identity and write a notify sub.
    Shared by the agent-tool auto-subscribe path (:func:`_maybe_auto_subscribe`) and
    the CLI create path (``hermes kanban create``, gated by ``kanban.cli_auto_subscribe``
    in ``hermes_cli.kanban._cmd_create``). See ``_resolve_notify_target`` for the
    identity rules. ``explicit_home=(home_sid, caller_sid)``: the create named its home
    explicitly; a home that is not the caller's subscribes the home (:func:`_home_target`).
    ``home_fallback``: when the caller has no channel of its own (script/cron), an explicit
    home with a routable chat is subscribed directly (:func:`routable_home_target`).
    Any exception is logged at WARNING and swallowed (False)."""
    target = None
    try:
        target = _resolve_notify_target(
            require_platform_identity=require_platform_identity, wake=wake)
        if target is None and home_fallback and explicit_home is not None:
            target = routable_home_target(explicit_home[0], wake=wake)
            if target is None:
                return False
        elif target is None:
            return False  # CLI / cron / test — no persistent channel
        if explicit_home is not None:
            target = _home_target(task_id, explicit_home[0], explicit_home[1], target,
                                  wake=wake)
        if target is None:
            return False
        original_chat = target["chat_id"]
        if not takeover:
            target = _redirect_excluded_chat(task_id, target)
            if target is None:
                return False
        from hermes_cli import kanban_db_notify as _kbn
        # Inheritance and explicit subscriptions already encode the delivery policy.
        # Auto-subscribe must not turn a passive destination into an agent wake; an
        # explicit ``wake=True`` (boomerang wake implies it) does, through the same
        # one-waker claim (Prism 2ddacd377db2).
        mine = [sub for sub in _kbn.list_notify_subs(conn, task_id)
                if sub["platform"] == target["platform"] and sub["chat_id"] == target["chat_id"]
                and (sub["thread_id"] or "") == (target["thread_id"] or "")]
        if mine and not (wake is True and target["delivery_mode"] in _kbn.NOTIFY_WAKE_MODES
                         and all(s["delivery_mode"] not in _kbn.NOTIFY_WAKE_MODES for s in mine)):
            return True
        outcome = _kbn.add_notify_sub(conn, task_id=task_id, takeover=takeover,
                                      preserve_live_owner=target["chat_id"] != original_chat, **target)
        return outcome != "kept"
    except Exception as _exc:
        logger.warning(
            "subscribe_calling_session failed: %r (platform=%r key_set=%r)",
            _exc, target["platform"] if target else "", bool(target and target["chat_id"]))
        return False


@_kanban_handler("kanban_unblock")
def _handle_unblock(args: dict, **kw) -> str:
    """Transition a blocked task to ready, or todo while parents remain open."""
    _reject_delegated_child_mutation("kanban_unblock")
    _require_orchestrator_tool("kanban_unblock")
    tid = args.get("task_id")
    _check(tid, "task_id is required")
    tid = str(tid)
    _enforce_worker_task_ownership(tid)
    with _board(args.get("board"), verb="unblock", card_ids=(tid,)) as (kb, conn):
        store = kb.SqliteRecordStore(conn)
        _check(store.unblock_task(tid), f"could not unblock {tid} (not blocked or unknown)")
        return _ok(task_id=tid, **_fields(store.get_task(tid), ("status",)))


@_kanban_handler("kanban_link")
def _handle_link(args: dict, **kw) -> str:
    """Add a parent→child dependency edge after the fact (cycles/self-links/running
    children → ValueError). A worker linking its OWN running card proves ownership
    with its run id so the dependency-block handoff still works."""
    _reject_delegated_child_mutation("kanban_link")
    parent_id = args.get("parent_id")
    child_id = args.get("child_id")
    _check(parent_id and child_id, "both parent_id and child_id are required")
    kind = args.get("kind")
    with _board(args.get("board"), verb="link", card_ids=(parent_id, child_id)) as (kb, conn):
        # ValueError also covers an unknown kind.
        store = kb.SqliteRecordStore(conn)
        gated = store.link_tasks(
            parent_id=parent_id, child_id=child_id, kind=kind,
            expected_child_run_id=_worker_run_id(str(child_id)))
        from hermes_cli import kanban_after_merge
        kind = kb.normalize_link_kind(kind)
        return _ok(parent_id=parent_id, child_id=child_id, gated=gated, kind=kind,
                   gate=kanban_after_merge.describe_gate(parent_id, child_id, kind),
                   **({"gated_by": parent_id} if gated else {}))


# --- Home-session guard binding (see kanban_db.check_home_session) ---

def _caller_profile() -> Optional[str]:
    """Same resolution as ``_persisted_identity`` (bound override, dispatcher pin,
    process home) but None, not ``"worker"``, when nothing names a profile."""
    try:
        from hermes_cli.profiles import current_profile_name
        return current_profile_name(None) or None
    except Exception:
        return None


def _with_mutation_actor(handler):
    """Bind the calling session/profile for the kanban_db home-session guard. The
    guard itself lives in ONE place (``kanban_db._home_session_guarded``); this only
    tells it who is calling. Session ids mirror exactly what ``kanban_create`` stamps
    (origin id, then the resolved current id), so a card created by this session
    always matches it. ``foreign_ok`` is the audited override for acting on another
    session's card."""

    @functools.wraps(handler)
    def wrapped(args: dict, **kw) -> str:
        from hermes_cli import kanban_db as _kb
        from agent.subagents.background import _current_origin_session_id

        with _kb.mutation_actor(
            session_ids=(_current_origin_session_id(), _current_session_id()),
            profile=_caller_profile(),
            foreign_ok=(args or {}).get("foreign_ok"),
            surface="tool",
        ):
            return handler(args, **kw)

    return wrapped


def _with_linear(handler):
    """Every kanban tool runs through this (no tool list). When a linear board is configured: after the verb commits,
    flush what it wrote (kanban_linear_out.after_verb, bounded) and put the receipt in the result object as
    ``"linear": {"status", "reason"}``. Otherwise the handler (``linear_backend_configured`` is the only cost)."""

    @functools.wraps(handler)
    def wrapped(args: dict, **kw) -> str:
        from hermes_cli import kanban_db as kb
        if not kb.linear_backend_configured():
            return handler(args, **kw)
        from hermes_cli.kanban_linear_out import after_verb, verb_marks
        marks = verb_marks(_target_file(args))
        out = handler(args, **kw)
        if not marks:
            return out
        # only what the call wrote: a returned or named card id is never flushed; a named one only goes first
        named = [(args or {}).get(k) for k in ("task_id", "parent_id", "child_id")]
        receipt = after_verb(marks, [t for t in named if isinstance(t, str)])
        if receipt is None:
            return out
        try:
            obj = json.loads(out)
        except (TypeError, ValueError):
            obj = None
        return json.dumps({**obj, "linear": receipt} if isinstance(obj, dict) else {"result": out, "linear": receipt})

    wrapped._linear_wrapped = True
    return wrapped


def _target_file(args: Any) -> Optional[str]:
    """The file of the board the tool call targets (the same resolution as :func:`_board`), or None. Marked only, so a
    write to an enrolled file named nowhere in the config (an imported copy) still reports repair; never a flush."""
    try:
        from hermes_cli import kanban_board_select as kbsel
        from hermes_cli import kanban_db as kb
        board = (args or {}).get("board")
        ids = [str(c) for c in ((args or {}).get("task_id"),) if c]
        if not (isinstance(board, str) or ids or kb.raw_db_pin() or kbsel.bare_verb_policy() == kbsel.BARE_VERB_DEFAULT):
            return None   # nothing names a board (a parent-routed create): the configured boards are marked
        slug = kbsel.resolve_slug(board if isinstance(board, str) else None, verb="linear-receipt", card_ids=ids)
        return str(kb.kanban_db_path(None if slug == kb.PINNED_SLUG else slug))
    except Exception:
        return None


# --- Registration (order preserved: it is the order tools appear in the schema) ---

# kanban_list / kanban_unblock route the board and are hidden from task workers.
_ORCHESTRATOR_TOOLS = frozenset({"kanban_list", "kanban_unblock"})
_TOOLS = (
    ("kanban_show", KANBAN_SHOW_SCHEMA, _handle_show, "📋"),
    ("kanban_list", KANBAN_LIST_SCHEMA, _handle_list, "📋"),
    ("kanban_complete", KANBAN_COMPLETE_SCHEMA, _with_mutation_actor(_handle_complete), "✔"),
    ("kanban_block", KANBAN_BLOCK_SCHEMA, _with_mutation_actor(_handle_block), "⏸"),
    ("kanban_schedule", KANBAN_SCHEDULE_SCHEMA, _with_mutation_actor(_handle_schedule), "⏰"),
    ("kanban_request_review", KANBAN_REQUEST_REVIEW_SCHEMA,
     _with_mutation_actor(_handle_request_review), "👀"),
    ("kanban_request_changes", KANBAN_REQUEST_CHANGES_SCHEMA,
     _with_mutation_actor(_handle_request_changes), "↩"),
    ("kanban_heartbeat", KANBAN_HEARTBEAT_SCHEMA, _handle_heartbeat, "💓"),
    ("kanban_comment", KANBAN_COMMENT_SCHEMA, _handle_comment, "💬"),
    ("kanban_attach", KANBAN_ATTACH_SCHEMA, _handle_attach, "📎"),
    ("kanban_attach_url", KANBAN_ATTACH_URL_SCHEMA, _handle_attach_url, "📎"),
    ("kanban_attachments", KANBAN_ATTACHMENTS_SCHEMA, _handle_attachments, "📎"),
    ("kanban_attachment_read", KANBAN_ATTACHMENT_READ_SCHEMA, _handle_attachment_read, "📎"),
    ("kanban_create", KANBAN_CREATE_SCHEMA, _handle_create, "➕"),
    ("kanban_unblock", KANBAN_UNBLOCK_SCHEMA, _with_mutation_actor(_handle_unblock), "▶"),
    ("kanban_link", KANBAN_LINK_SCHEMA, _with_mutation_actor(_handle_link), "🔗"))

for _name, _sch, _handler, _emoji in _TOOLS:
    _gate = _check_kanban_orchestrator_mode if _name in _ORCHESTRATOR_TOOLS else _check_kanban_mode
    _handler = _with_linear(_handler)
    registry.register(name=_name, toolset="kanban", schema=_sch, handler=_handler, emoji=_emoji,
                      check_fn=_gate, compat_args=_UNDECLARED_ARGS.get(_name, ()),
                      # _kanban_handler rejects unknown keys before anything else and each handler
                      # words its own missing-field errors, so required arguments stay with it.
                      self_checked_args=_sch["parameters"].get("required", ()))
