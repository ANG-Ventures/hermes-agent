"""Background ``delegate_task`` units on the kanban worker runtime (option C, gateway side).

Spec: docs/dev/delegate-background-on-kanban-runtime.md §5. One unit = one card on the internal
``delegations`` board, spawned at dispatch through the dispatcher's own ``spawn_now`` and run by
``hermes -p <profile> delegation-unit`` (``tools/delegation_unit_worker.py``). The durable
registry (``state/async-delegations.json``) stays the delivery truth; the card carries only the
process lifecycle, and its end is the gateway's signal to drain the record (§5.4).

This module holds:

* §5.1 the eligibility predicate (an allowlist that fails closed);
* §5.2 ``launch_unit``: card + spawn, and the in-process supersede on any failure;
* §5.4 the card-end drain, the lost-card check and the boot observer records;
* §5.5 ``cancel_unit``: archive the unit's card (the only gateway path that stops a unit).
"""
from __future__ import annotations

import contextlib
import contextvars
import itertools
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from agent.memory_provider import spawn_context_thread
from agent.subagents.redaction import read_log_tail
from tools import async_delegation_store as _store
from tools.delegation_store.held import report as report_held, warn_left_behind
from tools.delegation_store.spill import prune_unclaimed, refusal, remove, set_aside, spilled_results
from tools.delegation_store.units import UnitsUnavailable
from tools.delegation_unit_store import (
    HOME_STORE_FAILURES, SET_ASIDE, attempt_of, card_of_store, delete_leftovers, import_begun, import_pending, import_unit_store,
    imports_on, leave_unit_store, left_for_process, page_dropped_result, proves_owner, store_size,
    unit_store_dir)

logger = logging.getLogger("agent.subagents.background")

#: Card event that marks a unit's record drained (delivered, settled); the card status alone is not
#: the marker, so a ``/stop`` that archives a card whose runner already wrote ``done`` still drains.
DRAINED_EVENT = "delegation_drained"
#: Card events of a child that failed while its siblings run: written by the unit's process, then by the gateway that
#: told the parent (so a restarted gateway does not tell it again).
CHILD_FAILED_EVENT = "delegation_child_failed"
CHILD_FAILED_TOLD_EVENT = "delegation_child_failed_told"
#: What the early notice shows of the child's result entry.
NOTICE_FIELDS = ("task_index", "status", "error", "failure_reason", "duration_seconds", "live_transcript")
#: Card statuses that end a unit: the runner completed it, K2 parked it, or a cancel archived it.
ENDED_STATUSES = ("done", "blocked", "archived")
#: The ``delegations`` card of a unit whose record is terminal or missing is archived after this.
STALE_CARD_SECONDS = 48 * 3600
#: Terminal backends whose filesystem a unit in another process sees as the gateway does (§5.1.4).
ELIGIBLE_BACKENDS = frozenset({"local", "ssh"})
#: Registry state -> live record status (§5.4 step 3); any other state is not settled yet.
SETTLE_STATUS = {"done": "completed", "failed": "error", "cancelled": "cancelled"}
#: argv element that names the runner (never a substring match, §5.4 Boot).
RUNNER_ARG = "delegation-unit"

_dispatcher_lock = threading.Lock()
_dispatcher_active = False


# ── §5.1 eligibility ────────────────────────────────────────────────────────


def set_dispatcher_active(active: bool) -> None:
    """The gateway's embedded dispatcher took (True) or released (False) the singleton lock.

    Without a dispatcher in this process nothing reaps a crashed unit worker (§5.1.5)."""
    global _dispatcher_active
    with _dispatcher_lock:
        _dispatcher_active = bool(active)


def dispatcher_serves_here() -> bool:
    """A dispatcher serves the delegations board in this process and no estop is engaged."""
    with _dispatcher_lock:
        if not _dispatcher_active:
            return False
    try:
        from gateway.kanban_watchers_common import _kanban_dispatch_allowed

        return bool(_kanban_dispatch_allowed())
    except Exception:
        return False


#: Beside the machine-global ``.dispatcher.lock``: the lock holder rewrites it while it holds the lock.
DISPATCHER_HEARTBEAT = ".dispatcher.heartbeat"
#: The lock holder's beat thread. It beats on its own clock: a tick can outlast the freshness window
#: many times over (5 to 19 minutes on the Studio, t_6f416afb), and the holder is no less live for it.
HEARTBEAT_THREAD = "kanban-dispatcher-heartbeat"
#: A heartbeat older than ``max(HEARTBEAT_TICKS * interval, HEARTBEAT_MIN_SECONDS)`` is not live.
HEARTBEAT_TICKS = 3
HEARTBEAT_MIN_SECONDS = 180.0


def _heartbeat_path() -> Path:
    from hermes_cli import kanban_db as kb

    return kb.kanban_home() / "kanban" / DISPATCHER_HEARTBEAT


def _hostname() -> str:
    import socket

    try:
        return socket.gethostname() or "unknown"
    except Exception:
        return "unknown"


def write_dispatcher_heartbeat(interval_s: float) -> None:
    """The dispatcher-lock holder is ticking (§5.1.5). Best effort: a missed write only makes other
    gateways' units run in-process until the next tick."""
    try:
        path = _heartbeat_path()
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"pid": os.getpid(), "host": _hostname(),
                                   "interval_s": float(interval_s)}), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        logger.debug("async_delegation_kanban_heartbeat_write_failed", exc_info=True)


_beat: Optional[Tuple[threading.Thread, threading.Event]] = None


def start_dispatcher_heartbeat(interval_s: float) -> None:
    """The lock holder beats from now until :func:`clear_dispatcher_heartbeat`, whatever its tick is doing."""
    global _beat
    _stop_dispatcher_heartbeat()
    write_dispatcher_heartbeat(interval_s)
    stop = threading.Event()
    period = min(max(float(interval_s), 1.0), HEARTBEAT_MIN_SECONDS / HEARTBEAT_TICKS)

    def _run() -> None:
        while not stop.wait(period):
            write_dispatcher_heartbeat(interval_s)

    thread = spawn_context_thread(_run, name=HEARTBEAT_THREAD)
    with _dispatcher_lock:
        _beat = (thread, stop)
    thread.start()


def _stop_dispatcher_heartbeat() -> None:
    global _beat
    with _dispatcher_lock:
        beat, _beat = _beat, None
    if beat is not None:
        beat[1].set()
        beat[0].join(timeout=5.0)  # a write in flight lands before the caller removes the file


def clear_dispatcher_heartbeat() -> None:
    """Stop beating and drop the heartbeat on release, only if it is this process's own."""
    _stop_dispatcher_heartbeat()
    try:
        path = _heartbeat_path()
        if json.loads(path.read_text(encoding="utf-8-sig")).get("pid") == os.getpid():
            path.unlink()
    except Exception:
        pass


def dispatcher_live_on_host() -> bool:
    """A live dispatcher serves the delegations board on this host and no estop is engaged (§5.1.5).

    True in the lock holder itself; elsewhere a read-only check of the holder's heartbeat: same host,
    fresh mtime, pid alive. Unknown or unreadable is False (the unit stays in-process, I6)."""
    if dispatcher_serves_here():
        return True
    try:
        from gateway.kanban_watchers_common import _kanban_dispatch_allowed
        from gateway.status import _pid_exists

        path = _heartbeat_path()
        age = time.time() - path.stat().st_mtime
        beat = json.loads(path.read_text(encoding="utf-8-sig"))
        pid, interval = beat.get("pid"), float(beat.get("interval_s") or 0)
        if type(pid) is not int or pid <= 0 or beat.get("host") != _hostname():
            return False
        if not 0 <= age <= max(HEARTBEAT_TICKS * interval, HEARTBEAT_MIN_SECONDS):
            return False
        return bool(_pid_exists(pid)) and bool(_kanban_dispatch_allowed())
    except Exception:
        return False


def _terminal_backend() -> str:
    from tools.terminal_tool import _session_scope

    return str(_session_scope().env_type or "")


def ineligible_reason(*, durable_spec: Optional[Dict[str, Any]], children: List[Any],
                      cwd: Optional[str]) -> Optional[str]:
    """None when the unit takes the kanban runtime, else the first §5.1 condition that is not
    positively true. Unknown answers count as false: the unit stays in-process (I6)."""
    if durable_spec is None:
        return "no_durable_record"
    try:
        from agent.subagents.config import _get_background_runtime

        if _get_background_runtime() != "kanban":
            return "knob_in_process"
    except Exception:
        return "knob_unreadable"
    if any(getattr(c, "_inherit_mode", None) == "fork" for c in children):
        return "fork_child"
    try:
        backend = _terminal_backend()
    except Exception:
        return "backend_unreadable"
    if backend not in ELIGIBLE_BACKENDS:
        return f"backend_{backend or 'unknown'}"
    # A unit's runner is a new agent process on this host. In-process, its children wait for pool hosts instead.
    from hermes_cli import studio_agent_pause

    if studio_agent_pause.state() is not None:
        return studio_agent_pause.CODE
    if not dispatcher_live_on_host():
        return "no_dispatcher"
    if not cwd or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        return "no_session_cwd"
    try:
        from tools.builtin.files.state import cross_process_locks_available

        if not cross_process_locks_available():
            return "no_file_locks"
    except Exception:
        return "no_file_locks"
    return None


def log_ineligible(reason: str, delegation_id: Optional[str]) -> None:
    """Record why a durable unit stays in-process. INFO when the knob asked for the kanban runtime
    (an operator must see which §5.1 condition failed), DEBUG when the knob itself is ``in_process``."""
    level = logging.DEBUG if reason == "knob_in_process" else logging.INFO
    logger.log(level, "async_delegation_kanban_ineligible delegation_id=%s ineligible_reason=%s",
               delegation_id, reason)


def parent_route(parent_agent: Any, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """The non-secret route the runner rebuilds the parent from (§5.2.1). ``requested_provider`` is the
    CONFIGURED name (a named custom endpoint), never the resolved generic provider."""
    requested = getattr(parent_agent, "requested_provider", None)
    requested = requested if isinstance(requested, str) and requested else None
    explicit = str(cfg.get("base_url") or "").strip() or None
    route = {"requested_provider": requested, "model": getattr(parent_agent, "model", None) or None,
             "explicit_base_url": explicit}
    if _anonymous_custom(parent_agent, requested):
        # An anonymous custom endpoint (no ``custom:<name>`` to re-resolve by) exists only as the
        # parent's base_url: re-resolving the bare name lands on the profile's default endpoint. The
        # worker keys the parent's own credential on this URL, never on the bare name (1b48ed1b0fa3).
        parent_url = str(getattr(parent_agent, "base_url", None) or "").strip() or None
        route["parent_base_url"] = parent_url
        if explicit is None:
            route["explicit_base_url"] = parent_url
    return route


def _anonymous_custom(parent_agent: Any, requested: Optional[str]) -> bool:
    from agent.subagents.config import _RUNTIME_PROVIDER_CUSTOM

    if getattr(parent_agent, "provider", None) != _RUNTIME_PROVIDER_CUSTOM:
        return False
    if (requested or "").startswith(f"{_RUNTIME_PROVIDER_CUSTOM}:"):
        return False
    # A configured provider requested by its raw name (``lab``) re-resolves by that name too.
    if requested and requested.strip().lower() != _RUNTIME_PROVIDER_CUSTOM:
        from hermes_cli.runtime_provider_custom import has_named_custom_provider

        return not has_named_custom_provider(requested)
    return True


# ── kanban plumbing ─────────────────────────────────────────────────────────


def _kb():
    from hermes_cli import kanban_db as kb

    return kb


def _board() -> str:
    from hermes_cli.kanban_delegations_board import DELEGATIONS_BOARD

    return DELEGATIONS_BOARD


def _board_exists() -> bool:
    return bool(_board_state())


def _board_state() -> Optional[bool]:
    """True/False: the delegations board positively exists/does not; None: the check itself failed."""
    try:
        return bool(_kb().board_exists(_board()))
    except Exception:
        return None


def card_body(delegation_id: str, attempt_id: str, profile_home: Path) -> str:
    """Rows written before ``card_kind`` are known by this line (``kanban_delegations_board.unit_evidence``)."""
    return json.dumps({"delegation_id": delegation_id, "attempt_id": attempt_id,
                       "profile_home": str(profile_home)}, sort_keys=True)


def parse_card_body(body: Optional[str]) -> Dict[str, Any]:
    """The JSON line the dispatch wrote; the home stamp (``origin:`` line) may follow it."""
    for line in str(body or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict) and value.get("delegation_id"):
                return value
    return {}


# ── §5.2 dispatch ───────────────────────────────────────────────────────────


def launch_unit(*, delegation_id: str, attempt_id: str, profile_home: Path, profile: Optional[str],
                goal: str, cwd: str, session_id: Optional[str],
                spawn_fn: Optional[Callable] = None, slot_key: Optional[str] = None,
                flagship_reason: Optional[str] = None) -> Dict[str, Any]:
    """Create the unit's card and spawn its runner now (§5.2 steps 2-3).

    The card is a container for an already-authorized delegation: it is pinned to the model the
    runner will run (the durable ``execution.model``), so the flagship guard judges that route and
    not the assignee profile's default (t_7e0f9dab). ``flagship_reason`` is delegate_task's own
    audited ``allow_flagship_reason``, carried through create_task's override (authority still
    judged there).

    Returns ``{"ok": True, "task_id", "pid"}``, or ``{"ok": False, "error"}`` after archiving any
    card it made: the caller then supersedes the attempt and runs the unit in-process (§5.2.4). A pause-hold
    refusal adds ``"paused": <reason>``: the host is closed to new work, so the caller must not run it at all."""
    kb = _kb()
    from hermes_cli import kanban_db_dispatch as kbd

    board = _board()
    task_id = None
    try:
        if not profile:
            raise RuntimeError(f"no profile owns {profile_home}")  # never a silent "default"
        model, provider = _execution_route(delegation_id, profile_home)
        if _granted_inherited_default(profile, model, provider, flagship_reason):
            # The unit runs the profile default the operator's standing grant covers: leave the
            # card unpinned so create_task's default-route branch applies that grant (Prism
            # f226ee06e5ba round 3); a pin plus a reason would demand per-call operator authority.
            model = provider = None
        reason = _flagship_reason(delegation_id, model, flagship_reason)
        kb.create_board(board)
        with kb.connect_closing(board=board) as conn:
            task_id = kb.create_task(
                conn, title=f"deleg {delegation_id}: {str(goal or '')[:60]}",
                body=card_body(delegation_id, attempt_id, profile_home),
                assignee=profile, workspace_kind="dir", workspace_path=cwd, max_retries=1,
                max_runtime_seconds=None, session_id=session_id or None,
                idempotency_key=attempt_id, board=board, created_by=profile, delegation_unit=True,
                model_override=model, provider_override=provider,
                # The runner reads its route from the delegation registry, never from this pin
                # (K1 argv): a lane catalog that does not list the id must not refuse the container
                # (Prism f226ee06e5ba round 2). The write leaves the ``model force:`` audit comment.
                force_model_reason=(f"delegation {delegation_id}: container card; the unit runs "
                                    "the route already resolved by delegate_task") if model else None,
                flagship_override_reason=reason,
                flagship_override_author=profile if reason else None,
            )
            # ``slot_key``: the call's shared pool slot, so a boot observer of a multi-unit call
            # holds ONE slot as the dispatching gateway did (not one per unit).
            block = {"board": board, "task_id": task_id,
                     **({"slot_key": slot_key} if slot_key and slot_key != delegation_id else {})}
            if not _store.set_kanban_block(delegation_id, attempt_id, block, profile_home=profile_home):
                raise RuntimeError("attempt no longer current before spawn")
            pid = kbd.spawn_now(conn, task_id, board=board, spawn_fn=spawn_fn)
        return {"ok": True, "task_id": task_id, "pid": pid}
    except Exception as exc:
        # Fenced = no card exists, or it is archived (a started runner's card read stops it). An
        # unfenced card may still have a runner: the caller must not run the unit a second time.
        # The attempt is still ``running`` while its card is archived and the runner waited on: hold the
        # card-end watcher off it until the caller has superseded it (Prism 3209d222e4a1).
        if task_id:
            hold_launch_fence(task_id)
        fenced = not task_id or (_archive_quietly(task_id) and _runner_gone(task_id))
        out = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "task_id": task_id, "fenced": fenced}
        if isinstance(exc, kbd.SpawnNowPaused):
            out["paused"] = exc.reason    # policy refusal: the caller must not fall back (Prism 0f110d29ad76)
        return out


def _execution_route(delegation_id: str, profile_home: Path) -> Tuple[Optional[str], Optional[str]]:
    """``(model, provider)`` the unit's runner runs, from its durable ``execution`` block.

    The provider is the delegation's named one (``credential_ref.provider``, e.g. ``custom:<name>``),
    else ``execution.provider``, so a ``lane/model`` id is never re-split onto an inferred lane. A
    provider the card-pin policy refuses as-is (a single-sub pin or pre-rename alias, which would need
    ``--pin-sub``) is left off: the pin only feeds the flagship guard, it never routes the runner."""
    with _store.locked_registry(profile_home, write=False, snapshot=True) as registry:
        record = registry["records"].get(delegation_id)
    execution = record.get("execution") if isinstance(record, dict) else None
    execution = execution if isinstance(execution, dict) else {}
    model = str(execution.get("model") or "").strip() or None
    ref = execution.get("credential_ref")
    provider = str((ref.get("provider") if isinstance(ref, dict) else None)
                   or execution.get("provider") or "").strip() or None
    if not model:
        return None, None
    from hermes_cli.model_policy import pinned_sub_provider_error

    if provider and pinned_sub_provider_error(model, provider):
        provider = None
    return model, provider


def _granted_inherited_default(profile: str, model: Optional[str], provider: Optional[str],
                               audited: Optional[str]) -> bool:
    """True when the unit inherits ``profile``'s own resolved default ROUTE (no audited per-call
    flagship pin) and ``kanban.flagship_profile_allowances`` grants that default. The whole route must
    match, model id AND provider: an unpinned card runs the profile default, so a same-id unit on
    another provider would be silently re-routed onto the granted lane (Prism cbbaea6f30b8). An
    explicit pin (``audited`` set) is never covered, the same as the grant itself."""
    from hermes_cli.model_policy import assignee_default_model, profile_flagship_allowance

    if not model or not provider or (audited or "").strip():
        return False
    default = assignee_default_model(profile)
    route = _default_route(profile, default)
    if route is None or route != _route_key(provider, model):
        return False
    return bool(profile_flagship_allowance(profile, default))


def _route_key(provider: str, model: str) -> Tuple[str, str]:
    """``(provider, model id)`` normalized; a ``provider/`` prefix on the id is the provider itself."""
    provider, model = provider.strip().casefold(), model.strip()
    if model.casefold().startswith(provider + "/"):
        model = model[len(provider) + 1:]
    return provider, model


def _default_route(profile: str, default: Optional[str]) -> Optional[Tuple[str, str]]:
    """The provider + model the profile's default resolves to the way startup reads it: the
    ``lane/`` prefix of the default when present, else the profile's ``model.provider``. ``None``
    when either half is unknown (fail closed: the pinned path decides)."""
    default = str(default or "").strip()
    if not default or default.startswith("<"):
        return None
    if "/" in default:
        lane, _, rest = default.partition("/")
        return _route_key(lane, rest) if lane and rest else None
    from hermes_cli.model_policy import _profile_effective_config
    from hermes_cli.profiles import resolve_profile_env

    try:
        cfg = _profile_effective_config(Path(resolve_profile_env(profile)) / "config.yaml")
    except Exception:
        return None
    section = cfg.get("model") if isinstance(cfg, dict) else None
    lane = str((section.get("provider") if isinstance(section, dict) else None) or "").strip()
    if not lane or lane.casefold() == "auto":
        return None
    return _route_key(lane, default)


def _flagship_reason(delegation_id: str, model: Optional[str], audited: Optional[str]) -> Optional[str]:
    """The override reason a flagship execution model carries onto its container card, else ``None``.

    delegate_task's audited ``allow_flagship_reason`` when the caller pinned the flagship; otherwise
    the unit inherits the delegating agent's own route (no per-call gate exists in-process either).
    ``create_task`` still judges the author's authority (``require_flagship_authority``): this only
    names why, it never grants."""
    from hermes_cli.model_policy import flagship_model_match

    if not flagship_model_match(model):
        return None
    why = (audited or "").strip() or f"inherits the delegating agent's route {model}"
    return f"delegation {delegation_id}: {why}"


#: Cards of failed launches whose attempt the dispatch worker is still fencing/superseding: the card-end
#: watcher leaves them alone, or it would fail the attempt and the in-process fallback would be refused.
_launch_fence: set = set()
_launch_fence_lock = threading.Lock()


def hold_launch_fence(task_id: str) -> None:
    with _launch_fence_lock:
        _launch_fence.add(task_id)


def release_launch_fence(task_id: Optional[str]) -> None:
    with _launch_fence_lock:
        _launch_fence.discard(task_id)


def _fenced_launch(task_id: str) -> bool:
    with _launch_fence_lock:
        return task_id in _launch_fence


#: How long a failed launch waits for an archived card's runner to exit (it reads its card every 5 s).
FENCE_WAIT_SECONDS = 12.0


def _runner_gone(task_id: str) -> bool:
    """The archived card's runner is positively not running (the process table proves it), waiting up
    to ``FENCE_WAIT_SECONDS``. An archive alone is not a fence: its kill is best effort and a runner
    may be between card reads. Unknown (unreadable scan) is never gone. Tagged leftovers are reaped."""
    deadline = time.monotonic() + FENCE_WAIT_SECONDS
    while True:
        procs = lineage_processes(task_id)
        if procs is not None and not any(_is_runner(p, task_id) for p in procs):
            _kill_leftovers(procs)
            return True
        if time.monotonic() >= deadline:
            logger.warning("async_delegation_kanban_unfenced task_id=%s scan=%s", task_id,
                           "unknown" if procs is None else "runner alive")
            return False
        time.sleep(0.5)


def _archive_quietly(task_id: str) -> bool:
    kb = _kb()
    try:
        with kb.connect_closing(board=_board()) as conn:
            return bool(kb.archive_task(conn, task_id, release_children=True))
    except Exception:
        logger.warning("async_delegation_kanban_archive_failed task_id=%s", task_id, exc_info=True)
        return False


# ── §5.5 cancel ─────────────────────────────────────────────────────────────


def cancel_unit(delegation_id: str, profile_home: Optional[Path]) -> None:
    """Archive the unit's card (the dispatcher's identity-checked kill); off-thread, never blocks
    the caller (a ``/stop`` on the gateway loop). The runner's own 5 s card read stops it too.

    The thread is only the fast path: the live record is marked ``kanban_cancel`` first, and every
    drain re-archives a marked unit's card until it has ended (a lost thread or a failed archive is
    retried); after a restart, boot re-marks a cancelled record whose card is still live."""
    _mark_cancel(delegation_id)
    try:
        with _store.locked_registry(profile_home, write=False, snapshot=True) as registry:
            record = registry["records"].get(delegation_id)
            task_id = ((record or {}).get("kanban") or {}).get("task_id") if isinstance(record, dict) else None
    except Exception:
        logger.warning("async_delegation_kanban_cancel_unreadable delegation_id=%s", delegation_id,
                       exc_info=True)
        return
    if not task_id:
        return
    thread = threading.Thread(target=_archive_quietly, args=(task_id,), daemon=True,
                              name=f"deleg-cancel-{delegation_id}")
    thread.start()


def _mark_cancel(delegation_id: str) -> None:
    from agent.subagents import background as ad

    with ad._records_lock:
        rec = ad._records.get(delegation_id)
        if rec is not None and rec.get("kanban_unit"):
            rec["kanban_cancel"] = True


def _replay_cancels(conn, live: Dict[str, str]) -> None:
    """Archive the card of every cancel-marked live unit whose card has not ended (durable cancel
    replay). Steady state (no marked unit) reads nothing."""
    from agent.subagents import background as ad

    with ad._records_lock:
        marked = [d for d in live if (ad._records.get(d) or {}).get("kanban_cancel")]
    kb = _kb()
    for delegation_id in marked:
        task_id = live.get(delegation_id)
        if not task_id:
            continue
        try:
            row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is not None and row["status"] not in ENDED_STATUSES:
                kb.archive_task(conn, task_id, release_children=True)
        except Exception:
            logger.warning("async_delegation_kanban_cancel_replay_failed task_id=%s", task_id, exc_info=True)


def _tell_failed_children(conn, running: Dict[str, str]) -> None:
    """Tell the parent of each running unit which children failed since the last pass. Steady state is one indexed read
    per running unit."""
    from agent.subagents import background as ad  # health: allow PLC0415 -- background imports this module
    from hermes_cli.kanban_db_graph import events_of_kind  # health: allow PLC0415 -- as _kb: loaded on first use

    kb = _kb()
    for delegation_id, task_id in running.items():
        try:
            failed = events_of_kind(conn, task_id, CHILD_FAILED_EVENT)
            if not failed:
                continue
            told = max((e.id for e in events_of_kind(conn, task_id, CHILD_FAILED_TOLD_EVENT)), default=0)
            failed = [e for e in failed if e.id > told]
            if not failed:
                continue
            with ad._records_lock:
                n_tasks = len((ad._records.get(delegation_id) or {}).get("goals") or [])
            with kb.write_txn(conn):
                kb._append_event(conn, task_id, CHILD_FAILED_TOLD_EVENT, {"delegation_id": delegation_id})
            for event in failed:
                ad.push_task_failure_notice(delegation_id, event.payload or {}, n_tasks=n_tasks)
        except Exception:
            logger.warning("async_delegation_kanban_child_failure_untold task_id=%s", task_id, exc_info=True)


def cancelled_during_launch(delegation_id: str, attempt_id: str, profile_home: Path) -> bool:
    """The record left ``running`` on *attempt_id* (cancelled) while the card was being spawned."""
    try:
        record = _records_of(profile_home).get(delegation_id) or {}
    except Exception:
        return False
    return (record.get("state") == "cancelled"
            and (record.get("attempt") or {}).get("attempt_id") == attempt_id)


def cancel_fn(delegation_id: str, profile_home: Optional[Path]) -> Callable[[], None]:
    return lambda: cancel_unit(delegation_id, profile_home)


# ── §5.4 delivery ───────────────────────────────────────────────────────────


def _put(payloads: List[Dict[str, Any]], profile_home: Path) -> None:
    if not payloads:
        return
    from terminal_backends.process_registry import process_registry

    for payload in payloads:
        payload["_registry_profile_home"] = str(profile_home)
        process_registry.completion_queue.put(payload)
        logger.info("async_delegation_kanban_drained delegation_id=%s event_id=%s",
                    payload.get("delegation_id"), payload.get("event_id"))


def _log_tail(task_id: str, limit: int = 2048) -> str:
    try:
        return read_log_tail(_kb().worker_logs_dir(board=_board()) / f"{task_id}.log", limit)
    except OSError:
        return ""


def _terminal_settled(record: Dict[str, Any]) -> bool:
    """The record is terminal and its terminal event left ``pending`` (or it never had one)."""
    if record.get("state") not in SETTLE_STATUS:
        return False
    return not any(isinstance(e, dict) and e.get("type") == "async_delegation" and e.get("state") == "pending"
                   for e in record.get("outbox") or [])


def _mark_drained(conn, task_id: str, delegation_id: str, status: str) -> int:
    """Archive the card, THEN record the drained marker (1). An archive error leaves the card unmarked
    (0), so the next drain (or boot cleanup) retries it; the marker only ever names an archived card."""
    kb = _kb()
    if status != "archived":
        try:
            if not kb.archive_task(conn, task_id, release_children=True):
                row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if row is None or row["status"] != "archived":
                    return 0
        except Exception:
            logger.warning("async_delegation_kanban_archive_failed task_id=%s", task_id, exc_info=True)
            return 0
    with kb.write_txn(conn):
        kb._append_event(conn, task_id, DRAINED_EVENT, {"delegation_id": delegation_id})
    return 1


def _records_of(profile_home: Path) -> Dict[str, Dict[str, Any]]:
    with _store.locked_registry(profile_home, write=False, snapshot=True) as registry:
        return {k: v for k, v in registry["records"].items() if isinstance(v, dict)}


def _ended_cards(conn) -> List[Any]:
    # Filtered by the body's ``profile_home`` by the caller: the home, not a profile NAME (which
    # differs between launch spellings), is what the registry is keyed on.
    # ``+e.kind`` keeps the probe on the per-card index: by kind, each card walks every drained event.
    marks = ",".join("?" for _ in ENDED_STATUSES)
    return conn.execute(
        f"SELECT id, status, body, created_at, "
        "(SELECT MAX(e.created_at) FROM task_events e WHERE e.task_id = tasks.id) AS ended_at "
        f"FROM tasks WHERE status IN ({marks}) "
        "AND NOT EXISTS (SELECT 1 FROM task_events e WHERE e.task_id = tasks.id AND +e.kind = ?)",
        (*ENDED_STATUSES, DRAINED_EVENT),
    ).fetchall()


def _live_kanban_units(profile_home: Path) -> Dict[str, str]:
    """``{delegation_id: task_id}`` of this profile's live kanban records in memory (dispatched here
    or observed at boot): the set the lost-card check re-reads every tick."""
    from agent.subagents import background as ad

    home = str(Path(profile_home).resolve())
    with ad._records_lock:
        return {rid: str(r.get("kanban_task_id") or "") for rid, r in ad._records.items()
                if r.get("kanban_unit") and r.get("status") in ad._LIVE_STATES
                and str(Path(str(r.get("registry_profile_home") or "")).resolve()) == home}


#: How long one pass may look for units' processes and import: the gateway's completion watcher waits for the pass.
UNIT_IMPORT_BUDGET_SECONDS = 10.0
#: How often a store left because its unit's process was not confirmed gone is looked at again.
LEFT_UNIT_RETRY_SECONDS = 60.0
_left_checked: Dict[str, float] = {}
#: The profiles of whose stores this process has said that ``delegation.unit_store: home`` leaves them alone.
_said_not_imported: set[str] = set()


def _in_time(deadline: Optional[float]) -> bool:
    return deadline is None or time.monotonic() < deadline


def runner_gone(task_id: str, directory: Path, scan: Optional[Callable[[str], Optional[List[Any]]]] = None,
                *, deadline: Optional[float] = None) -> bool:
    """The process table proves that no process of the card's runner is left to write its own store in *directory*.
    Unlike the lost-card check this counts every process that may be the runner, whoever runs it (``_may_be_runner``).
    A store that another user's process made proves nothing here: this user cannot read that process. Nor does a scan
    that *deadline* (monotonic) cut short."""
    if not proves_owner(directory):
        return False
    hidden: List[Any] = []
    procs = scan(task_id) if scan is not None else lineage_processes(task_id, hidden=hidden, deadline=deadline)
    if procs is None or any(_is_runner(p, task_id) for p in procs):
        return False
    settle_by = time.monotonic() + 1.0
    while hidden := [p for p in hidden if not _in_time(deadline) or _may_be_runner(p, task_id)]:
        if not _in_time(settle_by) or not _in_time(deadline):
            return False
        time.sleep(0.05)  # one that is just starting or exiting reads as empty for a moment
    return True


def _may_be_runner(proc: Any, task_id: str) -> bool:
    """Of a process whose environment does not say whose it is. By its command line when that can be read. When not:
    yes for a process of this user, except a kernel thread. Another user's is not: the runner made the store as this
    user (``proves_owner``), and macOS hides the command line of every process of another user, some 460 on a desktop."""
    import psutil  # health: allow PLC0415 -- as in lineage_processes: only a scan of the process table needs it

    try:
        with contextlib.suppress(psutil.AccessDenied):
            if proc.cmdline():
                return _is_runner(proc, task_id)
        return _same_user(proc) and not _kernel_thread(proc.pid)
    except psutil.NoSuchProcess:  # or a zombie: it writes no more
        return False
    except psutil.Error:
        return True


def _same_user(proc: Any) -> bool:
    """Real and effective uid ours: a setuid process (sudo, login) we can neither read nor signal is not ours."""
    if not hasattr(os, "getuid"):
        return True
    uids = proc.uids()
    return uids.real == uids.effective == os.getuid()  # windows-footgun: ok (guarded above)


def _kernel_thread(pid: int) -> bool:
    """Linux says so in the process's flags (PF_KTHREAD); a kernel thread has no command line and no environment."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        return bool(int(stat.rpartition(")")[2].split()[6]) & 0x00200000)
    except (OSError, ValueError, IndexError):
        return False


def dropped_at(record: Any) -> Optional[float]:
    """When the unit's result was dropped because it had waited too long (``MAX_COMPLETION_REPLAY_AGE_SECONDS``)."""
    events = record.get("outbox") or [] if isinstance(record, dict) else []
    return next((float(e.get("delivered_at") or 0.0) for e in events
                 if isinstance(e, dict) and e.get("drop_reason") == "stale_completion"), None)


def dropped_results(profile_home: Path) -> Dict[str, float]:
    """Every such unit the registry still knows, and when."""
    return {d: at for d, r in _records_of(profile_home).items() if (at := dropped_at(r)) is not None}


def cards_of_unit(profile_home: Path, directory: Path) -> set[str]:
    """The cards that ran the attempt whose store is *directory*: by the store itself, the registry and the note of a
    left store. Empty: unknown."""
    cards = {left_for_process(directory), card_of_store(directory)}
    try:
        cards |= {str((r.get("kanban") or {}).get("task_id") or "") for r in _records_of(profile_home).values()
                  if unit_store_dir(profile_home, attempt_of(r)) == directory}
    except Exception:  # health: allow BLE001 -- the store may still name it
        logger.warning("async_delegation_kanban_registry_unreadable home=%s", profile_home, exc_info=True)
    return cards - {""}


class _UnitImports:
    """One pass's imports of ended units' own stores (``delegation.unit_store: own``) into the profile's store."""

    def __init__(self, profile_home: Path, scan: Optional[Callable[[str], Optional[List[Any]]]]) -> None:
        self.home, self.scan = profile_home, scan
        self.deadline: Optional[float] = None  # starts with the pass's first scan or import
        self.imported = False
        self.held: set[str] = set()  # the attempts whose results waited for their store until this pass

    def _import(self, directory: Path) -> bool:
        self._start_clock()
        if self.imported and not _in_time(self.deadline):  # the first one gets something done in any case
            return False
        self.imported = True
        try:
            return import_unit_store(self.home, directory, deadline=self.deadline)
        except (*HOME_STORE_FAILURES, OSError) as exc:
            if isinstance(exc, HOME_STORE_FAILURES):
                self.deadline = 0.0  # it would refuse the next unit too
            logger.warning("async_delegation_unit_import_waiting unit=%s: %s", directory.name, exc)
            return False

    def _start_clock(self) -> bool:
        """Whether this started it."""
        if self.deadline is not None:
            return False
        self.deadline = time.monotonic() + UNIT_IMPORT_BUDGET_SECONDS
        return True

    def _writing(self, task_id: str, directory: Path) -> Optional[bool]:
        """Whether a process may still write the store. None: the pass had no time to find out, the next one looks. A
        first scan that alone takes the pass's whole time is an answer: the next one would take as long."""
        if import_begun(directory):
            return False  # one proof is enough: since then the store is under another name, where no process opens it
        first = self._start_clock()
        if not first and not _in_time(self.deadline):
            return None
        if runner_gone(task_id, directory, self.scan, deadline=self.deadline):
            return False
        return True if first or _in_time(self.deadline) else None

    def report_drop(self, delegation_id: str, unit: Any) -> None:
        """Page when the result of a unit whose store held it back until this pass had waited too long to be queued."""
        if attempt_of(unit) in self.held and dropped_at(_records_of(self.home).get(delegation_id)):
            page_dropped_result(unit_store_dir(self.home, attempt_of(unit)), delegation_id)

    def settled(self, task_id: str, unit: Any) -> bool:
        """The sessions of *unit* (what names its attempt) are in the profile's store, or its own store was left for
        an operator, or it had none: its result may be queued. False: a later pass comes back."""
        if not import_pending(self.home, unit):
            return True
        self.held.add(attempt_of(unit))
        directory = unit_store_dir(self.home, attempt_of(unit))
        if (writing := self._writing(task_id, directory)) is not False:
            if writing is None or _inconclusive_expired(task_id) is None:
                return False
            try:
                leave_unit_store(directory, "its process was not confirmed gone", task_id)
            except OSError as exc:
                logger.warning("async_delegation_unit_import_waiting unit=%s: %s", directory.name, exc)
                return False
        elif not self._import(directory):
            return False
        _inconclusive_since.pop(task_id, None)
        return True

    def _stray(self, directory: Path) -> bool:
        if not import_pending(self.home, {"attempt_id": directory.name}):
            return True  # left, which its note's turn decides, or imported meanwhile
        cards = cards_of_unit(self.home, directory)
        if not cards:
            try:
                leave_unit_store(directory, "neither the store nor the registry names its card")
            except OSError as exc:
                logger.warning("async_delegation_unit_import_waiting unit=%s: %s", directory.name, exc)
            return True
        return all(self._writing(card, directory) is False for card in cards) and self._import(directory)

    @contextlib.contextmanager
    def sweeping(self) -> Iterator[None]:
        """Sweep after the block, also when it could not read the board."""
        try:
            yield
        finally:
            self.sweep()

    def sweep(self) -> None:
        """What needs no board: a finished unit whose card cannot be read or did not end (its result still waits for
        the card, as every unit's does), a store that was left while its unit's process might still write it, a delete
        that was cut short, and a store no pass will come to: a process that outlived the import opened it anew."""
        root = self.home / "delegation-units"
        paths = [p for p in root.iterdir() if p.suffix != SET_ASIDE] if root.is_dir() else []
        if not paths:
            return
        if not imports_on():
            count = len({p.name.partition(".")[0] for p in paths if p.suffix != ".done"})
            if count and str(self.home) not in _said_not_imported:
                _said_not_imported.add(str(self.home))
                logger.warning(
                    "async_delegation_unit_stores_not_imported home=%s count=%d: delegation.unit_store is home, so the gateway "
                    "leaves them alone. `hermes sessions import-unit --list` names them, `hermes sessions import-unit "
                    "<attempt>` imports one", self.home, count)
            return
        live = _live_kanban_units(self.home)
        try:
            records = _records_of(self.home)
        except Exception:  # health: allow BLE001 -- unreadable now: these units wait, what follows does not need it
            logger.debug("async_delegation_kanban_registry_unreadable home=%s", self.home, exc_info=True)
            records = None
        ended = [(task_id, record) for delegation_id, task_id in live.items() if task_id
                 and (record := (records or {}).get(delegation_id)) is not None and record.get("state") != "running"]
        for task_id, record in sorted(ended, key=lambda e: store_size(self.home, e[1])):
            self.settled(task_id, record)
        for path in paths:
            directory, now = path.with_name(path.name.partition(".")[0]), time.monotonic()
            if (now - _left_checked.get(str(path), float("-inf")) < LEFT_UNIT_RETRY_SECONDS
                    and not import_begun(directory)):
                continue
            if self.deadline is not None and not _in_time(self.deadline):
                return  # the next pass goes on here
            _left_checked[str(path)] = now
            if path.suffix == ".done":
                self._start_clock()
                settled = delete_leftovers(self.home, directory, deadline=self.deadline)
            elif path.suffix != ".left":
                settled = records is not None and self._stray(directory)
            else:
                task_id = left_for_process(directory)
                settled = bool(task_id) and self._writing(task_id, directory) is False and self._import(directory)
            if settled:
                _left_checked.pop(str(path), None)


def drain_profile(profile_home: Path, boot_id: str, *,
                  scan: Optional[Callable[[str], Optional[List[Any]]]] = None) -> Dict[str, int]:
    """One card-end-watcher pass for one served profile (§5.4). Call under that profile's scope.

    For each ended, not yet drained card: (0) import the unit's own store, if it has one,
    (1) fail a record still running on the card's attempt
    (the runner died before its terminal write), (2) queue that ONE record's pending events,
    (3) settle the live record, (4) once the terminal event left ``pending``, mark the card
    drained and archive it. Then the lost-card check for live units whose card did not show.
    Steady state (nothing ended, every live card present) is SQLite reads only: no registry lock."""
    out = {"drained": 0, "queued": 0, "failed": 0, "lost": 0}
    profile_home = Path(profile_home)
    home = profile_home.resolve()
    if str(home) in _cancel_scan_pending and _board_state():
        observe_running(profile_home, boot_id, cancelled_only=True)  # retry the inconclusive boot read
    _deliver_spilled(profile_home, boot_id, out)
    live = _live_kanban_units(profile_home)
    if any(not task_id for task_id in live.values()):
        _refresh_cardless(profile_home, boot_id, live)
    imports, board = _UnitImports(profile_home, scan), _board_state()
    if board is None:
        imports.sweep()
        return out  # unknown is never absent: retried next tick
    if board is False:
        # No board, so no card of any live unit exists: each one is a lost card (the process table decides).
        _drain_lost(profile_home, boot_id, [(d, t) for d, t in live.items() if t], out, imports)
        imports.sweep()
        return out
    kb = _kb()
    with imports.sweeping(), kb.connect_closing(board=_board()) as conn:
        _replay_cancels(conn, live)
        ended = []
        for row in _ended_cards(conn):
            body = parse_card_body(row["body"])
            if body.get("delegation_id") and Path(str(body.get("profile_home") or "")).resolve() == home:
                ended.append((row, body))
        lost = []
        seen = {body["delegation_id"] for _, body in ended}
        _tell_failed_children(conn, {d: t for d, t in live.items() if t and d not in seen})
        for delegation_id, task_id in live.items():
            if delegation_id in seen or not task_id:
                continue
            try:
                present = conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone()
            except Exception:
                continue  # read error: unknown is never dead; retried next tick
            if present is None:
                lost.append((delegation_id, task_id))
        if not ended and not lost:
            return out
        try:
            records = _records_of(profile_home)
        except Exception:
            logger.debug("async_delegation_kanban_registry_unreadable home=%s", profile_home, exc_info=True)
            return out
        # Units with their own store last and the largest of them at the end: an import can wait on a busy store or take
        # several passes, and nothing else should wait with it.
        for row, body in sorted(ended, key=lambda e: store_size(profile_home, e[1])):
            delegation_id, attempt_id = body["delegation_id"], body.get("attempt_id")
            record = records.get(delegation_id)
            # A failed launch is fencing its card: its dispatch worker decides the outcome.
            if _fenced_launch(row["id"]) or not imports.settled(row["id"], body):
                continue
            if record is None:
                out["drained"] += _mark_drained(conn, row["id"], delegation_id, row["status"])
                continue
            if (record.get("attempt") or {}).get("attempt_id") != attempt_id:
                # Superseded (spawn failure, §5.2.4): the record belongs to its in-process attempt now.
                if record.get("state") != "running":
                    out["drained"] += _mark_drained(conn, row["id"], delegation_id, row["status"])
                continue
            if record.get("state") == "running":
                # The runner died without a result: what its children left (setsid'd tools carry the
                # K6 lineage tag) goes now, create-time checked; never a live runner process.
                procs = (scan or lineage_processes)(row["id"])
                waited = _inconclusive_expired(row["id"], row["ended_at"]) if procs is None else None
                if procs is None and waited is None:
                    continue  # scan unknown: a tool may still be writing; retry next tick (bounded)
                _inconclusive_since.pop(row["id"], None)
                _kill_leftovers([p for p in (procs or []) if not _is_runner(p, row["id"])])
                tail = _log_tail(row["id"])
                why = "unit worker ended without a result"
                if waited is not None:
                    why += (f" (dead runner; lineage scan inconclusive for {waited:.0f}s, "
                            "leftover tool processes could not be checked or reaped)")
                if _store.fail_attempt(delegation_id, str(attempt_id), f"{why}: {tail}",
                                       profile_home=profile_home, queued_boot_id=None):
                    out["failed"] += 1
            elif not _needs_enqueue(record, boot_id):
                # Its completion is already queued this boot (waiting on its ack): no registry write.
                settle(delegation_id, record.get("state"))
                if _terminal_settled(record):
                    out["drained"] += _mark_drained(conn, row["id"], delegation_id, row["status"])
                continue
            queued = _store.enqueue_record_outbox(delegation_id, boot_id, profile_home=profile_home)
            _put(queued, profile_home)
            out["queued"] += len(queued)
            fresh = _records_of(profile_home).get(delegation_id) or {}
            imports.report_drop(delegation_id, body)
            settle(delegation_id, fresh.get("state"))
            if _terminal_settled(fresh):
                out["drained"] += _mark_drained(conn, row["id"], delegation_id, row["status"])
        _drain_lost(profile_home, boot_id, lost, out, imports, records=records)
    return out


def _deliver_spilled(profile_home: Path, boot_id: str, out: dict[str, int]) -> None:
    """Write and queue every finished result whose unit gave up on the registry lock (any runtime).

    A file goes only once the registry holds its result; one it refuses for good is set aside."""
    path = _store.registry_path(profile_home)
    prune_unclaimed(path)
    warn_left_behind(path)
    waiting = spilled_results(path)
    if waiting:
        _store.shrink_registry(path)  # less to rewrite under the lock; the units that left these did not
    kept = []
    for spill, spilled in waiting:
        delegation_id = spilled["delegation_id"]
        held = import_pending(profile_home, spilled)  # written now, queued when its card has ended
        try:
            payload = _write_spilled(path, spill, spilled, None if held else boot_id)
        except UnitsUnavailable as exc:  # the file stays until the database is repaired; the next one may not need it
            kept.append((spill, spilled, exc))
            continue
        except (OSError, _store.RegistryError) as exc:  # a lock timeout, a full disk, an unreadable registry:
            # nothing was refused, so the file stays for the next tick
            logger.warning("async_delegation_spill_pending delegation_id=%s: %s", delegation_id, exc)
            break
        except Exception as exc:
            logger.warning("async_delegation_spill_refused delegation_id=%s", delegation_id, exc_info=True)
            set_aside(spill, type(exc).__name__)
            continue
        if payload is not None and not held:
            _put([payload], profile_home)
            out["queued"] += 1
    if kept:
        report_held(path, kept)


def _write_spilled(path: Path, spill: Path, spilled: dict[str, Any], boot_id: str | None) -> dict[str, Any] | None:
    """The payload to queue; None when the registry holds the result already, or refused it for good (set aside)."""
    home, looked = path.parent.parent, False
    while True:
        payload = _store.append_terminal(
            spilled["delegation_id"], spilled["attempt_id"], spilled["result"], spilled["status"], profile_home=home,
            queued_boot_id=boot_id, budget_seconds=0, from_spill=True, lost_unit=spilled.get("lost_unit"))
        if payload is not None:
            return payload
        # Locked: what it reads (a sidecar, too) decides whether the only other copy is deleted.
        with _store.locked_registry(home, write=False) as registry:
            why = refusal(registry, path, spilled)
        if looked or why != "unknown_record" or _store.remember_record(path, spill, spilled) is None:
            break
        looked = True  # the JSON file lost the unit, the rows have it: once more
    if why is None:
        remove(spill)
    else:
        set_aside(spill, why)
    return None


#: An ended card whose runner died is finalized after this long of inconclusive lineage scans: the card
#: ended, so its runner is gone, and an always-unreadable process table must not hold the result forever
#: (Prism 42bc969f2f92). Leftovers cannot be reaped then; the error is still delivered.
INCONCLUSIVE_SCAN_LIMIT_SECONDS = 600.0
_inconclusive_since: Dict[str, float] = {}


def _inconclusive_expired(task_id: str, ended_at: Any = None) -> Optional[float]:
    """Seconds the deferral has lasted once past the limit, else None. Measured from the card's last
    event (durable: a gateway restart does not restart the clock) or, without one, from this
    process's first inconclusive scan of it."""
    first = _inconclusive_since.setdefault(task_id, time.monotonic())
    waited = time.monotonic() - first
    try:
        waited = max(waited, time.time() - float(ended_at)) if ended_at is not None else waited
    except (TypeError, ValueError):
        pass
    if waited < INCONCLUSIVE_SCAN_LIMIT_SECONDS:
        return None
    logger.warning("async_delegation_kanban_scan_inconclusive_finalized task_id=%s after=%.0fs", task_id, waited)
    return waited


def _needs_enqueue(record: Dict[str, Any], boot_id: str) -> bool:
    """The record has a pending outbox event not yet queued by this boot."""
    return any(isinstance(e, dict) and e.get("state") == "pending" and e.get("queued_boot_id") != boot_id
               for e in record.get("outbox") or [])


def _drain_lost(profile_home: Path, boot_id: str, lost: List[Any], out: Dict[str, int],
                imports: _UnitImports, *, records: Optional[Dict[str, Dict[str, Any]]] = None) -> None:
    """Live units whose card is positively absent. A record the runner already finished is delivered
    (its pending events queued) before it is settled: no other path would find it again."""
    if not lost:
        return
    if records is None:
        try:
            records = _records_of(profile_home)
        except Exception:
            logger.debug("async_delegation_kanban_registry_unreadable home=%s", profile_home, exc_info=True)
            return
    for delegation_id, task_id in lost:
        record = records.get(delegation_id)
        if not imports.settled(task_id, record):
            continue
        if record is None or record.get("state") != "running":
            if record is not None:
                queued = _store.enqueue_record_outbox(delegation_id, boot_id, profile_home=profile_home)
                _put(queued, profile_home)
                out["queued"] += len(queued)
                imports.report_drop(delegation_id, record)
            settle(delegation_id, (record or {}).get("state") or "failed")
            continue
        if _lost_card(delegation_id, record, task_id, profile_home, boot_id, scan=imports.scan):
            out["lost"] += 1


def _refresh_cardless(profile_home: Path, boot_id: str, live: Dict[str, str]) -> None:
    """A live unit observed before its card was recorded: adopt the card id once the record has one;
    fail the unit when its launching gateway died without recording one (the boot rule, every tick)."""
    from agent.subagents import background as ad

    try:
        records = _records_of(profile_home)
    except Exception:
        return
    for delegation_id, task_id in list(live.items()):
        if task_id:
            continue
        durable = records.get(delegation_id) or {}
        recorded = str((durable.get("kanban") or {}).get("task_id") or "")
        if recorded:
            with ad._records_lock:
                rec = ad._records.get(delegation_id)
                if rec is not None:
                    rec["kanban_task_id"] = recorded
            live[delegation_id] = recorded
            continue
        if durable.get("state") != "running":
            _put(_store.enqueue_record_outbox(delegation_id, boot_id, profile_home=profile_home), profile_home)
            settle(delegation_id, durable.get("state") or "failed")
            continue
        if _fail_never_started(delegation_id, durable, profile_home, boot_id):
            settle(delegation_id, "failed")


def _fail_never_started(delegation_id: str, durable: Dict[str, Any], profile_home: Path, boot_id: str) -> bool:
    """A running kanban record with no card whose dispatching gateway is gone: no card and no runner
    exist, and none ever will. Deliver the error; never re-run (I3). False while the owner may live."""
    attempt = durable.get("attempt") or {}
    owner = str(attempt.get("owner_boot_id") or "")
    if (durable.get("kanban") or {}).get("task_id") or owner == boot_id or _boot_alive(owner):
        return False
    if _store.fail_attempt(delegation_id, str(attempt.get("attempt_id") or ""),
                           "background unit never started (gateway stopped while launching it)",
                           profile_home=profile_home, queued_boot_id=None):
        _put(_store.enqueue_record_outbox(delegation_id, boot_id, profile_home=profile_home), profile_home)
    return True


def _lost_card(delegation_id: str, record: Dict[str, Any], task_id: str, profile_home: Path,
               boot_id: str, *, scan=None) -> bool:
    """The card row is positively absent: fail the unit only when the process table proves no
    runner is alive; kill tagged leftovers first (create-time checked, I8)."""
    procs = (scan or lineage_processes)(task_id)
    if procs is None:
        return False  # scan unknown: retry next tick
    if any(_is_runner(p, task_id) for p in procs):
        return False
    _kill_leftovers(procs)
    attempt_id = str((record.get("attempt") or {}).get("attempt_id") or "")
    if not _store.fail_attempt(delegation_id, attempt_id, "unit card lost",
                               profile_home=profile_home, queued_boot_id=None):
        return False
    _put(_store.enqueue_record_outbox(delegation_id, boot_id, profile_home=profile_home), profile_home)
    settle(delegation_id, "failed")
    return True


def _is_runner(proc, task_id: Optional[str] = None) -> bool:
    """The unit's runner: its argv, or (``setproctitle`` rewrote argv) the canonical worker title."""
    try:
        cmdline = proc.cmdline() or []
    except Exception:
        return True  # unreadable: assume a live runner (unknown is never dead)
    if RUNNER_ARG in cmdline:
        return True
    if task_id:
        from hermes_cli.kanban_db import _proc_is_titled_worker

        return _proc_is_titled_worker(cmdline, task_id)
    return False


def lineage_processes(task_id: str, *, hidden: Optional[List[Any]] = None,
                      deadline: Optional[float] = None) -> Optional[List[Any]]:
    """Same-uid processes carrying this card's lineage tag (K6), as ``psutil.Process`` handles.
    None (unknown) when the process table or any same-uid environment cannot be read, or *deadline* passed first.
    *hidden* receives the processes that may carry it unseen: another user's, or the environment is denied or empty."""
    import psutil
    from hermes_cli.kanban_db import KANBAN_LINEAGE_ENV

    me, uid = os.getpid(), os.getuid() if hasattr(os, "getuid") else None
    found = []
    try:
        procs = list(itertools.takewhile(lambda _: _in_time(deadline), psutil.process_iter(["pid", "uids"])))
    except Exception:
        return None
    if not _in_time(deadline):
        return None
    prefix = f"{task_id}:"
    for proc in procs:
        if not _in_time(deadline):
            return None
        if proc.pid in (me, 0, 1):
            continue
        try:
            uids = proc.info.get("uids")
            # Same uid = real AND effective uid ours: a setuid process (sudo, login) we can neither
            # read nor signal is not ours, so its unreadable env does not make the scan unknown.
            if uid is not None and uids is not None and (uids.real != uid or uids.effective != uid):
                if hidden is not None:
                    hidden.append(proc)
                continue
            if _titled_worker(proc, task_id):
                found.append(proc)  # setproctitle overwrote argv and env: the title names the card
                continue
            env = proc.environ()
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            # Same uid but non-dumpable (Linux: systemd --user, sd-pam, ssh-agent, sshd-session): the
            # kernel hides its environ. Like the setuid skip above, it is not ours; counting it unknown
            # made every scan on a Linux host with a user session unknown, forever.
            if hidden is not None:
                hidden.append(proc)
            continue
        except Exception:
            return None
        tag = env.get(KANBAN_LINEAGE_ENV) or ""  # lineage-reader: ok — the lost-card reaper (spec §5.4)
        if tag.startswith(prefix):
            found.append(proc)
        elif not env and hidden is not None:
            hidden.append(proc)  # macOS answers so for a protected program
    return found


def _titled_worker(proc, task_id: str) -> bool:
    from hermes_cli.kanban_db import _proc_is_titled_worker

    try:
        return _proc_is_titled_worker(proc.cmdline() or [], task_id)
    except Exception:
        return False


def _kill_leftovers(procs: List[Any], grace: float = 5.0) -> None:
    import psutil

    live = []
    for proc in procs:
        try:
            if proc.is_running():  # psutil re-checks the create time: a reused pid is not ours
                proc.terminate()
                live.append(proc)
        except psutil.Error:
            continue
    _, alive = psutil.wait_procs(live, timeout=grace)
    for proc in alive:
        try:
            if proc.is_running():
                proc.kill()
        except psutil.Error:
            continue


def settle(delegation_id: str, state: Optional[str]) -> bool:
    """§5.4 step 3 (``async_delegation._settle_kanban_record``)."""
    from agent.subagents import background as ad

    return ad._settle_kanban_record(delegation_id, state)


# ── §5.4 boot ───────────────────────────────────────────────────────────────


def _boot_alive(boot_id: str) -> bool:
    if not boot_id:
        return False
    try:
        return bool(_store.is_boot_id_alive(boot_id))
    except Exception:
        return True  # unknown is never dead


#: Profile homes whose boot read of cancelled cards was inconclusive: each conclusive drain retries it.
_cancel_scan_pending: set = set()


def observe_running(profile_home: Path, boot_id: str, *, cancelled_only: bool = False) -> int:
    """Boot: one observer live record per running kanban record of this profile, so
    ``active_count``, ``has_live_for_session`` and ``/stop`` see the unit; and archive this
    profile's delegations cards older than 48 h whose record is terminal or missing.
    ``cancelled_only``: the drain's retry of an inconclusive boot read (cancelled records only)."""
    from agent.subagents import background as ad

    profile_home = Path(profile_home)
    try:
        records = _records_of(profile_home)
    except Exception:
        return 0
    added = 0
    home_key = str(profile_home.resolve())
    cancelled = _cancelled_with_live_card(records, profile_home)
    if cancelled is None:
        # Unknown is not live: observing every cancelled record would resurrect long-settled ones as
        # observers that never settle (Prism 68f494996a96). A later conclusive drain retries the read.
        _cancel_scan_pending.add(home_key)
        cancelled = set()
    else:
        _cancel_scan_pending.discard(home_key)
    for delegation_id, durable in records.items():
        if not _store.is_kanban_record(durable):
            continue
        if cancelled_only and delegation_id not in cancelled:
            continue
        if (durable.get("state") != "running" and delegation_id not in cancelled
                and not import_pending(profile_home, durable)):
            continue  # an ended unit whose own store is not imported is observed: its card may be gone
        if durable.get("state") == "running" and _fail_never_started(delegation_id, durable, profile_home, boot_id):
            continue
        source = durable.get("source") or {}
        route = durable.get("route") or {}
        goals = [str(t.get("goal") or "") for t in source.get("tasks") or [] if isinstance(t, dict)]
        with ad._records_lock:
            if delegation_id in ad._records:
                continue
            ad._records[delegation_id] = {
                "delegation_id": delegation_id,
                "goal": goals[0] if len(goals) == 1 else f"{len(goals)} parallel subagents",
                "goals": goals, "context": source.get("shared_context"), "role": "leaf",
                "model": (durable.get("execution") or {}).get("model"),
                "session_key": route.get("session_key", ""),
                "origin_ui_session_id": route.get("origin_ui_session_id", ""),
                "parent_session_id": route.get("parent_session_id"), "status": "running",
                "dispatched_at": durable.get("created_at"), "completed_at": None,
                "is_batch": source.get("kind") == "batch" or len(goals) > 1,
                "attempt_id": (durable.get("attempt") or {}).get("attempt_id"),
                "owner_boot_id": (durable.get("attempt") or {}).get("owner_boot_id"),
                "registry_profile_home": str(profile_home),
                "slot_key": (durable.get("kanban") or {}).get("slot_key") or delegation_id,
                "interrupt_fn": cancel_fn(delegation_id, profile_home), "progress_fn": None,
                "kanban_unit": True, "kanban_task_id": (durable.get("kanban") or {}).get("task_id"),
                **({"kanban_cancel": True} if delegation_id in cancelled else {}),
                "_context": contextvars.copy_context()}
        added += 1
    if not cancelled_only:
        _archive_stale_cards(records, profile_home)
    return added


def _cancelled_with_live_card(records: Dict[str, Dict[str, Any]], profile_home: Path) -> Optional[set]:
    """Cancelled kanban records whose card has not ended: the cancel's archive never landed (the
    gateway exited before its thread ran). Boot observes them so the drain replays the archive.
    None: the read was inconclusive (board check, connect or a card SELECT failed); the caller
    observes nothing and the drain retries the whole read on a later tick (Prism 3b8946d15b24,
    68f494996a96)."""
    candidates = {d: str((r.get("kanban") or {}).get("task_id") or "") for d, r in records.items()
                  if r.get("state") == "cancelled" and _store.is_kanban_record(r)
                  and (r.get("kanban") or {}).get("task_id")}
    if not candidates:
        return set()
    board = _board_state()
    if board is False:
        return set()
    if board is None:
        logger.warning("async_delegation_kanban_cancel_scan_inconclusive home=%s (board check failed)", profile_home)
        return None
    kb = _kb()
    out = set()
    try:
        with kb.connect_closing(board=_board()) as conn:
            for delegation_id, task_id in candidates.items():
                row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if row is not None and row["status"] not in ENDED_STATUSES:
                    out.add(delegation_id)
    except Exception:
        logger.warning("async_delegation_kanban_cancel_scan_inconclusive home=%s", profile_home, exc_info=True)
        return None
    return out


def _archive_stale_cards(records: Dict[str, Dict[str, Any]], profile_home: Path) -> None:
    if not _board_exists():
        return
    kb = _kb()
    cutoff = time.time() - STALE_CARD_SECONDS
    try:
        with kb.connect_closing(board=_board()) as conn:
            rows = conn.execute(
                "SELECT id, status, body FROM tasks WHERE status != 'archived' AND created_at < ? "
                "AND NOT EXISTS (SELECT 1 FROM task_events e WHERE e.task_id = tasks.id AND e.kind = ?)",
                (int(cutoff), DRAINED_EVENT)).fetchall()
            for row in rows:
                body = parse_card_body(row["body"])
                if Path(str(body.get("profile_home") or "")).resolve() != profile_home.resolve():
                    continue
                record = records.get(body.get("delegation_id") or "")
                # A terminal record whose completion is still pending is left to drain_profile.
                if (record is None or _terminal_settled(record)) and not import_pending(profile_home, body):
                    _mark_drained(conn, row["id"], str(body.get("delegation_id")), row["status"])
    except Exception:
        logger.warning("async_delegation_kanban_stale_archive_failed home=%s", profile_home, exc_info=True)
